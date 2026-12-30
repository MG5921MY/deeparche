"""智能体域命令——切换/倾向模式/新建/思考/供应商/模型/续接。

S3 2026-09-12 自 actions.py 拆分（产品编排·按域单源）。
"""

from __future__ import annotations

import os
from deeparche.core.command_grammar import CommandResult
from deeparche.orch.providers import api_key_env_name
from deeparche.product.orch.actions.base import (
    CommandContext,
    L_OK,
    L_WARN,
    L_ERR,
    L_DIM,
    rebuild_context_for_resume,
    rebind_hot_reload,
    require_writer_owner,
    save_session,
)
from deeparche.product.orch.model_state import (
    apply_to_components, resolve_model_state, write_command_state)
from deeparche.product.orch.actions.helpers import (
    emit_session_ref_error,
    _current_model_efforts,
    _replay_history,
)


def _refresh_agent_catalog(ctx: CommandContext) -> bool:
    """命令边界刷新 Agent Catalog（`/agent` 有参/无参共用）。

    DEC-000085 R3：两个 `/agent` 形式都先刷新；刷新失败保留旧快照并
    **可见告警**，不阻断已缓存预设的选择。`AgentCatalog.refresh` 自身
    只在成功时整体替换快照（失败不迁移、不 update 合并）。
    """
    catalog = getattr(ctx, "agent_presets", None)
    refresh = getattr(catalog, "refresh", None)
    if not callable(refresh):
        return False
    try:
        refresh()
        return True
    except Exception as exc:                                    # noqa: BLE001
        ctx.emit(f"  Agent Catalog 刷新失败（保留旧快照）: {exc}", L_WARN)
        return False


def cmd_agent(ctx: CommandContext, arg: str) -> CommandResult:
    """/agent [name] —— 切换智能体预设（同会话保留历史；缓存安全默认路径）。"""
    from deeparche.product.orch.agents import (
        FRAMEWORK_PROMPT, agent_options, apply_preset,
    )

    name = arg.strip()
    # 命令边界：有参/无参都刷新 catalog；目录新增/删除/改名立即一致。
    _refresh_agent_catalog(ctx)
    if not name:
        options = [(n, n, (d or "")[:40])
                   for n, d in agent_options(ctx.agent_presets)]
        name = ctx.select("选择智能体（输入过滤）", options)
        if name is None:
            ctx.emit("  已取消", L_DIM)
            return CommandResult.ok_result()
    # R-1（2026-10-06）：移除 "build" 旧别名（R1 不做兼容）。
    # B3：code 也必须来自命令边界刷新后的 catalog；不使用启动期
    # default_preset，也不因同名早退——同名显式请求同样完整 apply。
    new_preset = ctx.agent_presets.get(name)
    if new_preset is None:
        _avail = [n for n, _ in agent_options(ctx.agent_presets)]
        ctx.emit(f"  未找到预设: {name}（可用: {', '.join(_avail)}）", L_ERR)
        return CommandResult.user_error("not_found", "")
    has_history = len(ctx.context.turns) > 0
    # 覆盖级别（2026-08-16 裁决）：智能体 > [prompts] > 内置默认——
    # 用户显式选择的角色优先于全局配置（"具体胜过一般"；此前 [prompts]
    # 最高——选了角色却被全局提示词无声覆盖）
    # （FRAMEWORK_PROMPT 已在函数首导入——0.6.2 去重）
    new_prompt = (new_preset.system_prompt
                  or ctx.prompts_cfg.get("framework_prompt")
                  or FRAMEWORK_PROMPT)
    # 0.46：身份永远在 system——切换即重建（新 epoch，一次缓存重置）。
    rebuild_system = True
    if has_history:
        if not ctx.confirm("切换将重建 system（前缀缓存重置一次），继续？"):
            ctx.emit("  已取消切换", L_DIM)
            return CommandResult.ok_result()
    new_tools = apply_preset(
        ctx.loop, ctx.context, ctx.session, ctx.components, ctx.master_tools,
        new_preset, new_prompt,
        work_dir=ctx.work_dir,
        tools_config=(ctx.toml_config or {}).get("tools"),
        global_prompts=getattr(ctx, "global_prompts", None),
        global_model_calls=(ctx.toml_config or {}).get("model_calls"),
        force=True)
    ctx.tools = new_tools
    # 0.50.0 Phase 3：命令面同步到新 scoped registry（命令/补全/工具列表
    # 均读当前消费源；master 只是定义池）。
    ctx.master_tools = new_tools
    # 2026-08-13（第四轮审计 P1-2）：system 重建时 apply_preset 内部新建
    # context 并经 loop.context 传播——此前 ctx.context 不同步（指向旧对象
    # ——后续命令/持久化同步）。0.46：身份固定 system，不再有 prompt_mode。
    ctx.context = ctx.loop.context
    # 2026-08-13（复审遗漏 2）：apply_preset 新建 ContextManager 只拷 turns——
    # _persistent 清零——Skill 目录注入丢失（模型对 skill 失明）。对齐
    # resume 路径（actions.py:143）重注入 Skill 目录。
    # 2026-08-13（第二轮复审【新引入·P2】）：门控 rebuild_system——user 模式
    # （auto 有历史/显式 user）不重建 context——目录已在 _persistent——
    # 此前无条件注入导致重复（每轮切换线性增长）。
    if rebuild_system:
        # 2026-08-24（工具化——注入移除）：Skill 目录无需重注入——技能
        # 工具族常驻 tools 参数——重建 context 自动可用
        pass
    # 配置级 hook（[hooks].paths）：预设 hook 与全局 `[hooks].paths` 合并
    # （extend=追加 / replace=覆盖；加载失败显式报错——用户声明的代码资产，
    # 静默失效最坏）。
    _hooks_replace = (
        getattr(new_preset, "hooks_mode", "extend") == "replace"
        and getattr(new_preset, "hooks_configured", False))
    if new_preset.hooks or _hooks_replace:
        from deeparche.product.orch.hooks_loader import load_hooks
        preset_hooks = load_hooks(
            new_preset.hooks,
            str(new_preset.path) if new_preset.path
            else (ctx.work_dir or os.getcwd()))
        if _hooks_replace:
            ctx.loop.hooks = list(preset_hooks)
        else:
            _global_paths = ((ctx.toml_config or {}).get("hooks") or {}).get(
                "paths") or []
            _global_hooks = (load_hooks(list(_global_paths), ctx.work_dir)
                             if _global_paths else [])
            ctx.loop.hooks = [*_global_hooks, *preset_hooks]
    # 智能体级采样覆盖（[agent] 七字段）：非 None 值覆盖模型级——合并后
    # 重建 LLM（具体 > 一般——与提示词覆盖级别同哲学）。模型不在配置面
    # （0.50.0 D24：agent 不再指定模型；运行期 /model 仍是唯一模型切换面）。
    if new_preset.sampling is not None:
        # 2026-10-20（装配链审计 S1/F2/F5）：与 `/model` **同一实现**——此前本路径
        # 只抄了部分持有者（缺 loop.capabilities 与 checkpoint 落盘）。
        cur = ctx.components.llm.adapter
        merged = cur.sampling.merge(new_preset.sampling)
        spec = ctx.providers.get(ctx.provider)
        if spec is not None:
            st = resolve_model_state(
                cur.model, ctx.toml_config, spec=spec,
                explicit_effort=(ctx.session.checkpoint or {}).get("thinking_effort"),
                sampling=merged)
            apply_to_components(ctx.components, st, presets=ctx.cost_presets,
                                media_exts=ctx.media_exts)
            # PLAN-000425：先定稿 agent 再 persist=True——否则本次采样分支
            # 落盘的是旧 agent（命令末尾还会统一 save_session）。
            ctx.session.checkpoint["agent"] = new_preset.name
            write_command_state(ctx, st, persist=True)
            for _note in st.notes:
                ctx.emit(f"  {_note}", L_WARN)
    ctx.agent_prompt_text = new_prompt
    ctx.start_preset = new_preset
    ctx.session.checkpoint["agent"] = new_preset.name
    # PLAN-000425：命令级 durability——切换成功即落盘（与 /thinking 同入口），
    # 否则不发新消息直接退出后 resume 仍回到旧 agent。
    save_session(ctx)
    ctx.emit(f"  agent: {new_preset.name}（{new_preset.description}）", L_OK)
    ctx.emit(f"  提示词: system identity（原位重建）"
             f" | tools: {len(new_tools.names)} 个", L_DIM)
    return CommandResult.ok_result()


def cmd_thinking(ctx: CommandContext, arg: str) -> CommandResult:
    """/thinking [档位] —— 思考深度切换（无参循环 / 带参指定；会话级持久化）。"""
    from deeparche.llm.adapter import ThinkingConfig, next_effort
    parts = arg.split()
    efforts = _current_model_efforts(ctx)
    current = ctx.thinking_effort
    if len(parts) == 1:
        target = parts[0]
        if target not in efforts:
            ctx.emit(f"  未知档位: {target}（当前模型可用: {'/'.join(efforts)}）", L_ERR)
            return CommandResult.user_error("invalid_choice", "")
        current = target
    else:
        current = next_effort(current, efforts)
    ctx.thinking = True
    ctx.thinking_effort = current
    ctx.components.adapter.thinking = ThinkingConfig(enabled=True, effort=current)
    ctx.session.checkpoint["thinking_effort"] = current
    save_session(ctx)
    ctx.emit(f"  thinking: on ({current})", L_OK)
    ctx.emit(f"  可用档位: {'/'.join(efforts)} | 循环: /thinking | 指定: /thinking <档位>", L_DIM)
    return CommandResult.ok_result()


def _switch_provider_model(ctx: CommandContext, spec, model: str) -> bool:
    """供应商/模型切换（/provider /model 共用）：重建 adapter + 更新成本 + 持久化。

    会话（loop/context/tools/消息）零重建——下一轮请求即走新供应商。
    """
    # 2026-10-20（装配链审计 S1）：解析 / 应用组件 / 写命令面 **三处单点**——
    # H1–H6 不再由本函数手抄；覆盖语义恒定为空（见 model_state 模块 docstring）。

    st = resolve_model_state(
        model, ctx.toml_config, spec=spec,
        explicit_effort=(ctx.session.checkpoint or {}).get("thinking_effort"))
    apply_to_components(ctx.components, st, presets=ctx.cost_presets,
                        media_exts=ctx.media_exts)
    write_command_state(ctx, st, persist=True)
    for _note in st.notes:
        ctx.emit(f"  {_note}", L_WARN)
    ctx.emit(f"  model: {spec.id}/{model}（{spec.base_url}）", L_OK)
    # 2026-11-12（PROP-000038 / OUT-000229）：compact 能力投影——声明模态 +
    # 协议状态 + context/output/thinking 与 /config、启动台同源，不局部取样。
    from deeparche.orch.model_descriptor import build_model_descriptor
    from deeparche.product.orch.model_presentation import present_model
    _llm = getattr(getattr(ctx.components, "llm", None), "adapter", None)
    _win = getattr(getattr(ctx.components, "compaction", None),
                   "max_tokens", 0)
    _desc = build_model_descriptor(
        getattr(ctx, "active_spec", None) or spec,
        getattr(ctx, "model", "") or model,
        getattr(ctx, "toml_config", None),
        sampling=getattr(_llm, "sampling", None),
        thinking=getattr(ctx, "thinking", None),
        thinking_effort=getattr(ctx, "thinking_effort", None),
        max_output_tokens=getattr(ctx, "max_output_tokens", None),
        context_window=_win or None,
    )
    for _field in present_model(_desc, "compact"):
        if _field.key == "model":
            continue
        ctx.emit(f"  {_field.label}: {_field.value}", L_DIM)
    # 定价规则打印（2026-10-02 用户定稿——切换一次：命中规则透明）
    try:
        from deeparche.orch.providers import resolve_pricing
        _p, _psrc = resolve_pricing(spec, model, ctx.cost_presets)
        ctx.emit(f"  定价: {model} → {_psrc}", L_DIM)
    except Exception:  # noqa: BLE001 —— 打印失败不阻断切换
        pass
    # S1（2026-09-19）：fallback 链激活时提示链状态（全链重建策略可见——
    # 主连接随切换；备连接按各自 default_model 重建、与主重复者剔除）
    from deeparche.llm.fallback import FallbackLLM
    if isinstance(ctx.components.llm, FallbackLLM):
        _backups = [s.id for s in
                    getattr(ctx.components.llm, "fallback_specs", ())]
        ctx.emit(
            f"  fallback 链: primary="
            f"{getattr(ctx.components.llm, 'primary_id', '?')} | "
            f"backups={_backups or '（空）'}", L_DIM)
    return True


def _reject_non_dialogue_protocol(ctx: CommandContext, spec) -> CommandResult | None:
    """非对话协议（如 systemone）不得经 /provider /model 切换。"""
    from deeparche.llm.adapter import DIALOGUE_PROTOCOLS

    protocol = str(getattr(spec, "protocol", "") or "")
    if protocol in DIALOGUE_PROTOCOLS:
        return None
    ctx.emit(
        f"  供应商 {spec.id} 的协议 {protocol} 不是对话协议，"
        "不能用于 /provider 或 /model 对话切换；"
        "仅可用于判别/reviewer 配置", L_ERR)
    return CommandResult.user_error("invalid_provider", "")


def cmd_provider(ctx: CommandContext, arg: str) -> CommandResult:
    """/provider [id] —— 切换供应商（只切端点与凭证——会话零重建）。"""
    from deeparche.orch.providers import resolve_api_key, select_model
    parts = arg.split()
    if len(parts) == 1:
        pid = parts[0]
        spec = (ctx.providers or {}).get(pid)
        if spec is None:
            avail = '/'.join(ctx.providers) if ctx.providers else '（无——检查 [providers] 配置）'
            ctx.emit(f"  未找到供应商: {pid}（可用: {avail}）", L_ERR)
            return CommandResult.user_error("not_found", "")
    else:
        if not ctx.providers:
            ctx.emit("  无可用供应商（检查 [providers] 配置）", L_ERR)
            return CommandResult.user_error("unavailable", "")
        options = [(spec.id, spec.display, spec.base_url)
                   for spec in ctx.providers.values()]
        pid = ctx.select("选择供应商（输入过滤）", options)
        if pid is None:
            ctx.emit("  已取消", L_DIM)
            return CommandResult.ok_result()
        spec = ctx.providers[pid]
    rejected = _reject_non_dialogue_protocol(ctx, spec)
    if rejected is not None:
        return rejected
    if not resolve_api_key(spec):
        ctx.emit(f"  凭证缺失: 请设置环境变量 {api_key_env_name(spec.api_key)}", L_ERR)
        return CommandResult.user_error("missing_credential", "")
    try:
        model = select_model(spec, None)
    except ValueError as exc:
        ctx.emit(f"  {exc}", L_ERR)
        return CommandResult.user_error("invalid_model", "")
    try:
        switched = _switch_provider_model(ctx, spec, model)
    except ValueError as exc:
        ctx.emit(f"  {exc}", L_ERR)
        return CommandResult.user_error("invalid_provider", "")
    if switched:
        ctx.provider = spec.id
        return CommandResult.ok_result()
    return CommandResult.internal_error("switch_failed", "")


def cmd_model(ctx: CommandContext, arg: str) -> CommandResult:
    """/model [名称] —— 切换模型（当前供应商内）；/model <供应商>/<模型> 一步切换。"""
    from deeparche.orch.providers import resolve_api_key, select_model
    parts = arg.split()
    mname = parts[0] if len(parts) == 1 else None
    # D17（2026-10-09）：含 "/" 时**先按当前供应商的 models 整串精确匹配**。
    # `provider/model` 双段是既有设计（跨供应商一步切换），但它与「供应商的模型 id
    # 本身含 /」冲突——实测 `commandcode-gota` 的**全部**模型 id 都形如
    # `deepseek/deepseek-v4.1-flash` ⇒ 一律被当成"供应商=deepseek"解析，
    # 该供应商就只剩 default_model 可用（模型集合**无法显式选择**，且无绕过路径）。
    # 顺序反转（整串命中 ⇒ 当前供应商；否则再拆段）即可两者兼顾。
    cur_spec = (ctx.providers or {}).get(ctx.provider) or ctx.active_spec
    if (mname and "/" in mname
            and not (cur_spec is not None and mname in (cur_spec.models or []))):
        pid, mname = mname.split("/", 1)
        spec = (ctx.providers or {}).get(pid)
        if spec is None:
            avail = '/'.join(ctx.providers) if ctx.providers else '（无——检查 [providers] 配置）'
            ctx.emit(f"  未找到供应商: {pid}（可用: {avail}）", L_ERR)
            return CommandResult.user_error("not_found", "")
    else:
        spec = cur_spec
    if spec is None:
        ctx.emit("  无活动供应商（先用 /provider 切换）", L_ERR)
        return CommandResult.user_error("unavailable", "")
    rejected = _reject_non_dialogue_protocol(ctx, spec)
    if rejected is not None:
        return rejected
    if mname is None:
        if spec.models:
            options = [(m, m, "") for m in spec.models]
            mname = ctx.select(f"选择模型（{spec.display}，输入过滤）", options)
            if mname is None:
                ctx.emit("  已取消", L_DIM)
                return CommandResult.ok_result()
        else:
            ctx.emit(f"  供应商 {spec.id} 未限定模型列表，使用 /model <名称> 指定", L_DIM)
            return CommandResult.ok_result()
    else:
        # 模型引用解析（2026-10-02 别名机制——按需开启：未配 aliases 时=精确匹配）：
        # 节名精确 > alias（casefold）> name（casefold）；歧义可见拒绝
        from deeparche.orch.model_config import resolve_model_ref
        try:
            resolved = resolve_model_ref(
                mname, (ctx.toml_config or {}).get("models") or {},
                spec.models or [])
        except ValueError as exc:
            ctx.emit(f"  {exc}", L_ERR)
            return CommandResult.user_error("invalid_model", "")
        if resolved is not None:
            mname = resolved
    if not resolve_api_key(spec):
        ctx.emit(f"  凭证缺失: 请设置环境变量 {api_key_env_name(spec.api_key)}", L_ERR)
        return CommandResult.user_error("missing_credential", "")
    try:
        model = select_model(spec, mname)
    except ValueError as exc:
        ctx.emit(f"  {exc}", L_ERR)
        return CommandResult.user_error("invalid_model", "")
    try:
        switched = _switch_provider_model(ctx, spec, model)
    except ValueError as exc:
        ctx.emit(f"  {exc}", L_ERR)
        return CommandResult.user_error("invalid_model", "")
    if switched:
        ctx.provider = spec.id
        return CommandResult.ok_result()
    return CommandResult.internal_error("switch_failed", "")


def cmd_resume(ctx: CommandContext, arg: str) -> CommandResult:
    """内部恢复实现（由 `/sessions resume` 分发；不注册 `/resume` 命令）。

    `arg` 必须是已解析/已校验的会话 id；视图选择与交互列表由
    `actions.session._sessions_resume` 负责。
    """
    sid = arg.strip()
    if not sid:
        ctx.emit("用法：/sessions resume <main|subagent|all> <id>", L_ERR)
        return CommandResult.user_error("missing_value", "")
    from deeparche.product.orch.session_service import SessionService
    resolution = SessionService(
        ctx.session_mgr, work_dir=getattr(ctx, "work_dir", "")).resolve(
            sid, allow_missing=True)
    if resolution.error:
        emit_session_ref_error(ctx, resolution, action="恢复会话")
        return CommandResult.user_error(resolution.error, "")
    sid = resolution.session_id
    # RES-089：writable 恢复必须先 acquire（第二进程 session busy），
    # acquire 成功后才读取/修复 events/checkpoint（不复用 acquire 前缓存）。
    from deeparche.orch.session_lock import SessionBusy
    old_sid = str(getattr(ctx, "current_session_id", "") or "")
    acquire = getattr(ctx.session_mgr, "acquire_writer", None)
    release_fn = getattr(ctx.session_mgr, "release_writer", None)
    owner = ""
    if callable(acquire) or callable(release_fn):
        try:
            owner = require_writer_owner(ctx)
        except RuntimeError as exc:
            ctx.emit(f"  {exc}", L_ERR)
            return CommandResult.internal_error(
                "missing_writer_owner", str(exc))
    lease = None
    acquired_here = False
    if callable(acquire):
        held = getattr(ctx.session_mgr, "writer_lease", None)
        already = (held(sid) is not None) if callable(held) else False
        try:
            lease = acquire(sid, owner)
        except SessionBusy as exc:
            ctx.emit(f"  {exc}", L_ERR)
            return CommandResult.user_error("session_busy", "")
        acquired_here = not already

    def _release_new_lease() -> None:
        if lease is not None and acquired_here and callable(release_fn):
            release_fn(sid, owner)

    # P4 2026-10-22：主路径只读 events.jsonl（唯一真源，无 manifest 回退）。
    # Phase A：唯一恢复入口 = recover_window；缺接口 fail-visible。
    from deeparche.orch.event_journal import EventLogCorrupt
    _recover = getattr(ctx.session_mgr, "recover_window", None)
    if not callable(_recover):
        ctx.emit("  会话存储不支持 recover_window(session_id)——"
                 "旧存储已停用（无 recover/load 回退）", L_ERR)
        _release_new_lease()
        return CommandResult.user_error("unavailable", "")
    try:
        loaded = _recover(sid)
    except EventLogCorrupt as exc:
        ctx.emit(f"  会话 {sid} 损坏/不可读：{exc.path.name}:{exc.line_no}"
                 f"（{exc.detail}）", L_ERR)
        ctx.emit("  已拒绝投影/自动修复；请显式 recover_window 或换会话", L_WARN)
        _release_new_lease()
        return CommandResult.user_error("corrupt_session", "")
    except RuntimeError as exc:
        ctx.emit(f"  会话 {sid} 损坏/不可恢复：{exc}", L_ERR)
        ctx.emit("  已拒绝自动修复；请显式 recover_window 或人工审计/换会话", L_WARN)
        _release_new_lease()
        return CommandResult.user_error("corrupt_session", "")
    if not loaded:
        ctx.emit(f"  会话 {sid} 不存在（或缺少 events.jsonl——旧格式已停用）",
                 L_ERR)
        _release_new_lease()
        return CommandResult.user_error("not_found", "")
    # 0.45.8（R1/R2）：恢复前预检——旧格式/auto 一律可见拒绝（不进入状态变更）。
    from deeparche.core.context import SystemPromptSpec
    if SystemPromptSpec.from_dict(loaded.get("system_spec")) is None:
        ctx.emit(f"  会话 {sid} 无 SystemPromptSpec（0.45.7 及更早格式）——"
                 "0.45.8 不可恢复；请 /new 新建会话", L_ERR)
        _release_new_lease()
        return CommandResult.user_error("unsupported_schema", "")
    # PLAN-000500 G3：CLI resume 与 ProductRuntime 同源恢复——先封口
    # 未完成 turn pending + 补偿/清理 revert_journal，再构建恢复计划；
    # 恢复失败 fail-visible（不继续恢复，不覆盖未决 journal）。
    from deeparche.product.orch.revert import recover_session_revert_state
    _recovery = recover_session_revert_state(
        loaded.get("checkpoint"), getattr(ctx, "components", None),
        loaded.get("events") or ())
    if _recovery.get("error"):
        ctx.emit(f"  回退事务恢复失败：{_recovery['error']}"
                 "（recovery required）", L_ERR)
        _release_new_lease()
        return CommandResult.internal_error(
            "recovery_required", str(_recovery.get("error") or ""))
    # 恢复计划（单源——2026-09-14 "产品级单入口"）：规范化消息/检查点/
    # 身份别名/倾向文本/注入模式/软回退视图——与 --task 有状态续接、
    # 服务面（restore_product_state）共用同一构建入口。计划/预设校验先于
    # 状态变更（失败不遗留 current_session_id/scope）。
    from deeparche.product.orch.restore import (
        build_restore_plan,
        resume_agent_error,
    )
    plan = build_restore_plan(
        loaded, session_id=sid,
        presets=ctx.agent_presets, default_preset=ctx.default_preset,
        prompts_cfg=ctx.prompts_cfg,
        current_prompt_text=ctx.agent_prompt_text,
        # W12b 2026-09-24：快照 + WAL 尾合并（kill 中回合的单元补回）
        session_mgr=ctx.session_mgr)
    _agent_err = resume_agent_error(plan, ctx.agent_presets)
    if _agent_err:
        ctx.emit(f"  {_agent_err}", L_ERR)
        _release_new_lease()
        return CommandResult.user_error("unknown_agent", "")
    # M1.2d：resume 的 approval owner 必须是新 scope（不能复用旧 loop/service）。
    # 新 scope 挂旧 scope 为 parent：旧 close 可级联，新 close 不波及旧会话。
    from deeparche.orch.scope import SessionScope
    _old_scope = getattr(ctx, "scope", None)
    try:
        _new_scope = (_old_scope.child(session_id=sid)
                      if _old_scope is not None else SessionScope(session_id=sid))
    except Exception as exc:  # noqa: BLE001
        ctx.emit(f"  无法创建会话 scope：{exc}", L_ERR)
        _release_new_lease()
        return CommandResult.internal_error("scope_failed", str(exc))
    ctx.current_session_id = sid
    from deeparche.product.orch.restore import (
        apply_agent_identity,
        apply_goal_guard,
        apply_llm_settings,
    )
    ctx.messages_log = plan.messages
    ctx.session.checkpoint = plan.checkpoint

    # 身份应用（唯一主代理路径；D17：子代理会话恢复同样是主代理预设恢复，
    # 无 subagent 专项分支、不恢复父 invocation 收窄）
    tools_view, prompt_text, activated = apply_agent_identity(
        plan, loop=ctx.loop, components=ctx.components,
        master_tools=ctx.master_tools, presets=ctx.agent_presets,
        default_preset=ctx.default_preset, work_dir=ctx.work_dir,
        tools_config=(ctx.toml_config or {}).get("tools"))
    if prompt_text:
        ctx.agent_prompt_text = prompt_text
    if tools_view is not None:
        ctx.loop.tools = tools_view
        ctx.tools = tools_view
        # 0.50.0 Phase 3：命令面同步到新 scoped（后续 goal/help 判定）
        ctx.master_tools = tools_view
    if activated is not None:
        ctx.start_preset = activated
        ctx.emit(f"  agent: {plan.agent_name}（会话恢复）", L_DIM)

    # 会话级供应商/模型/思考深度恢复（副作用层——apply 单源）
    # 2026-10-19 修复（**同类装配遗漏**）：不再把 `ctx.*` 的**会话已解析值**
    # （thinking / thinking_effort / max_output_tokens / context_window）当 `cli`
    # 覆盖传进去——它们是为**当前进程的启动模型**解析的，而这里要恢复的是
    # **checkpoint 里保存的模型**；两者不同时会把旧模型的上限/档位带给被恢复模型
    # （同类 400）。模型参数由 `restore_llm_settings` 按**保存的模型**重解析；
    # 用户显式选过的思考档位由该函数从 `checkpoint["thinking_effort"]` 恢复。
    _st = apply_llm_settings(
        plan, components=ctx.components, providers=ctx.providers,
        toml_config=ctx.toml_config, cost_presets=ctx.cost_presets,
        provider=ctx.provider, model=ctx.model, media_exts=ctx.media_exts,
        # H8（OUT-000826）：显式传 CLI 自己的子代理管理器——恢复后其
        # active_spec 跟随 checkpoint 模型（与 API/WebUI resume 同单点）。
        subagent_mgr=ctx.subagent_mgr)
    if _st.restored and (_st.provider != ctx.provider or _st.model != ctx.model):
        ctx.emit(f"  model: {_st.provider}/{_st.model}（会话恢复）", L_DIM)
    if _st.effort and _st.effort != ctx.thinking_effort:
        ctx.emit(f"  thinking: on ({_st.effort})（会话恢复）", L_DIM)
    ctx.provider = _st.provider or ctx.provider
    # 2026-10-20（装配链审计 S1）：H4–H6 **单点回写**（含 max_output_tokens /
    # context_window / active_spec）——此前只回写前四项 ⇒ 命令面显示启动模型的值，
    # active_spec 陈旧还会带错 reviewer 的供应商继承与子代理供应商/计费。
    # persist=False：这些值本来就从 checkpoint 来，无需回写落盘。
    write_command_state(ctx, _st, persist=False)
    # 2026-11-12（PROP-000038 / OUT-000229）：恢复后的能力回执用 compact
    # 投影（与 /model /provider 同源）；model/thinking 已由上方恢复行表达。
    if _st.restored:
        from deeparche.orch.model_descriptor import build_model_descriptor
        from deeparche.product.orch.model_presentation import present_model
        _llm = getattr(getattr(ctx.components, "llm", None), "adapter", None)
        _win = getattr(getattr(ctx.components, "compaction", None),
                       "max_tokens", 0)
        _desc = build_model_descriptor(
            getattr(ctx, "active_spec", None),
            getattr(ctx, "model", "") or "",
            getattr(ctx, "toml_config", None),
            sampling=getattr(_llm, "sampling", None),
            thinking=getattr(ctx, "thinking", None),
            thinking_effort=getattr(ctx, "thinking_effort", None),
            max_output_tokens=getattr(ctx, "max_output_tokens", None),
            context_window=_win or None,
        )
        for _field in present_model(_desc, "compact"):
            if _field.key in ("model", "thinking"):
                continue
            ctx.emit(f"  {_field.label}: {_field.value}", L_DIM)
    for _note in _st.notes:
        ctx.emit(f"  {_note}", L_WARN)
    # 目标重启保护（2026-10-13）：被上个进程留在 `active` 的会话级目标按
    # `[tools.goal].on_restart` 自动暂停（默认）——否则恢复后回合边界会立刻自动续跑烧预算。
    # 提示由本调用点自己打印（F1：apply_* 不再接收 emit 回调——元数不匹配类缺陷结构性消除）
    from deeparche.product.tools.registry import goal_pack_enabled
    _goal_cfg = (ctx.toml_config or {}).get("tools")
    _goal_hint = apply_goal_guard(
        plan, work_dir=ctx.work_dir or os.getcwd(),
        tools_config=_goal_cfg,
        enabled=goal_pack_enabled(
            registry=(getattr(ctx, "tools", None)
                      or getattr(ctx, "master_tools", None)),
            tools_config=_goal_cfg))
    if _goal_hint:
        ctx.emit(_goal_hint, L_WARN)
    # 软回退截断：revert 未永久化时，恢复视图/上下文到回退点（对齐 Kilo 隐藏语义）
    view_count = plan.view_count
    # resume 核心恢复（统一编排层——CLI/TUI 共用；父会话 id 经动态 getter 跟随）
    context, loop = rebuild_context_for_resume(
        loaded, plan.transcript, view_count,
        loop=ctx.loop, components=ctx.components, tools=ctx.tools,
        background_runner=ctx.background_runner, subagent_mgr=ctx.subagent_mgr,
        agent_prompt_text=ctx.agent_prompt_text,
        scope=_new_scope, session_id=sid, work_dir=ctx.work_dir,
        workspace_checkpoint=ctx.session.checkpoint,
        tools_config=(ctx.toml_config or {}).get("tools"),
        writer_lease=lease, owner_id=owner,
        session_store=ctx.session_mgr)
    # 0.45.8：Session 只读投影从 Context 规格同步（不单边写）。
    _bind = getattr(ctx.session, "_bind_system_spec", None)
    if _bind is not None and context.spec is not None:
        _bind(context.spec)
    ctx.loop = loop
    ctx.context = context
    ctx.scope = _new_scope
    # resume 重建的 Context 已挂目标会话可写 journal ⇒ 不是 pending 新会话。
    ctx.pending_session = False
    # PLAN-000500 G3：恢复结果（清 journal / 补栈 / 补偿文件 / pending
    # 封口 gap）必须落盘——与 ProductRuntime 恢复后 save_session 同源，
    # 否则下次 open 会重复处理或覆盖未决状态。
    if _recovery.get("needs_save"):
        from deeparche.product.orch.actions.base import save_session
        try:
            save_session(ctx)
        except Exception as exc:  # noqa: BLE001 —— fail-visible
            ctx.emit(f"  回退日志恢复结果持久化失败：{exc}", L_ERR)
            return CommandResult.internal_error(
                "recovery_save_failed", str(exc))
    # RES-089：旧会话 journal 已在 rebuild 内收口 ⇒ 释放其 writable 租约
    # （目标租约保持到会话关闭）。
    if old_sid and old_sid != sid:
        if callable(release_fn):
            release_fn(old_sid, owner)
    # 恢复后的目标投影由 `rebuild_context_for_resume` 的同一原语完成
    # （CLI /sessions resume、--task 同源；避免在本动作重复接线）。
    # B4：resume 重建 loop 后立即重绑 hot-reload 句柄（current loop）。
    rebind_hot_reload(ctx.hot_reload_ref, loop=loop,
                      components=ctx.components,
                      master_tools=ctx.master_tools)

    from deeparche.llm.pricing import is_current_cost_schema
    saved_cost = loaded.get("cost_data", {})
    if (isinstance(saved_cost, dict)
            and is_current_cost_schema(saved_cost.get("schema"))
            and ctx.cost_tracker is not None):
        # 原地恢复（2026-09-13 修复）：内核 usage_sink 闭包绑定 tracker 实例——
        # from_dict 替换实例会让恢复后的用量写到旧对象（成本不再增长）。
        # restore_from 保持实例身份（语义与 from_dict 同源——含历史快照）。
        ctx.cost_tracker.restore_from(saved_cost)
        # 2026-09-11 v2：成本快照口径（记录时定价）——旧会话无快照明确提示
        _ct = ctx.cost_tracker
        _cost_txt = (f"{_ct.pricing.symbol}{_ct.total_cost:.4f}"
                     if _ct.cost_recorded else "未记录（旧会话无成本快照）")
        ctx.emit(f"  成本已恢复: {_cost_txt}", L_DIM)

    ctx.emit(f"  恢复会话: {sid}", L_DIM)
    _replay_history(ctx, title="已恢复的对话")
    ctx.emit("  继续对话（成本继续累计）", L_DIM)
    return CommandResult.ok_result()
