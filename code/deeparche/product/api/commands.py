"""
命令注册表（2026-08-05——api 层：业务命令装配；2026-08-26 薄壳化）。

理论来源（.tmp/参考项目 kilo/mimo）：命令注册表集中业务命令（kilo
Record<string, Info>；mimo 分 client slash（UI 本地）/ server slash（核心）
两级）。deeparche 等价划分：
- **业务命令**（本模块装配——实现已下沉 orch/actions.py）：/agent
  /sessions revert /sessions /save /provider /model /thinking /checkpoint
  /sessions fork 等——动作语义与渲染无关
- **能力命令**（builtin 各模块注册——2026-08-25 分离注册重建）：/tools
  /skills /persistent /mcp /subagent——随工具合一注册（CommandDef）
- **展示本地命令**（cli/tui 各自保留）：纯 UI 操作——/quit /clear
  /display /t /N（TUI 将来按自身特性实现）。`/verbose` 已于 2026-10-17 收编进
  注册表（与 `/cost-display` 同批），不再是本地命令——`--exec` 亦可执行；
  `/help` 同样已收编注册表（`register_commands` 注册，CLI/`--exec`/服务面同源）

2026-08-26（编排能力回归编排）：业务命令实现（_cmd_*）与 CommandContext
迁入 orch/actions.py（命令 handler 是编排动作——编排层单源）——本模块：
- 公共路径（2026-09-10 正规化）：CommandContext/L_* 级别常量/_cmd_* 名
  从 api 导入（实现单源 orch/actions.py——非第二实现）
- command_context_from（装配结果 → CommandContext 桥接工厂）
- register_commands（业务命令装配到 ToolRegistry——装配点）

设计原则：
- 命令 handler 只经 CommandContext 访问运行引用与展示注入——不直接
  import 展示层（api 不依赖 cli/tui）
- 反馈走 ctx.emit(text, level)——语义级（ok/warn/err/dim/info）——
  展示层按自身渲染器着色（CLI ANSI / TUI 将来 markup）——0 回归：
  文本内容与 CLI 现状一致
- 确认弹窗 ctx.confirm、选择器 ctx.select 由展示层注入（CLI 弹窗/选择器；
  TUI 将来内联面板/悬浮窗）
- 缓存安全：命令动作调 orch/actions（既有）——system 字节零变化
  （/agent system 重建路径的确认语义与 CLI 现状完全一致）

命令数据结构（CommandDef）与注册表（ToolRegistry 命令区）在 core——
本模块只提供业务命令装配（register_commands——builtin 能力命令
同样经 ToolRegistry.add_command——同一注册表——双通道分离：模型视图
list_schemas 零命令——命令视图 find_command 零工具）。

用法：
    registry = ToolRegistry()                # 单一注册表（工具 + 命令）
    register_commands(registry)              # 注册全部业务命令
    spec = registry.find_command("/agent")   # 分发（别名解析）
    spec.handler(ctx, arg_str)
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from deeparche.core.tools import CommandDef, ToolRegistry
# 清理能力全集单源（core CATEGORIES）——/cleanup 语法 choices 不另写字面量
from deeparche.core.request_cleanup import CATEGORIES as CLEANUP_CATEGORIES

# 2026-08-26（编排能力回归编排）：命令实现/上下文/反馈级别下沉
# orch/actions.py——本模块 re-export（依赖方向 api → orch）
# 2026-08-26（编排能力回归编排）：命令实现/上下文下沉 orch/actions.py
# ——本模块只导入**实际使用面**（R1 2026-09-21：删除死导入与旧私有名别名；
# 私有辅助不再经本模块 re-export——测试请从单源 orch.actions 导入）
from deeparche.product.orch.actions import (
    # 命令上下文（单一权威）
    CommandContext,
    cmd_agent,
    # /approval（2026-09-29——审批模式三端同源接线）
    cmd_approval,
    cmd_auth,
    cmd_checkpoint,
    cmd_checkpoints,
    cmd_compact,
    cmd_config,
    cmd_cost,
    cmd_cost_display,
    cmd_diff,
    # /help（P2 2026-09-25——注册表单源：CLI/--exec/服务面同源）
    cmd_help,
    cmd_max_turns,
    cmd_model,
    cmd_name,
    cmd_new,
    cmd_provider,
    cmd_verbose,
    # 业务命令实现（公共名——actions 单源）
    cmd_save,
    cmd_sessions,
    cmd_thinking,
    # /workspace（2026-09-29——工作区登记三端同源接线）
    cmd_workspace,
    # 2026-10-01（命令面补全·第 2 步）：目录域命令（/pwd 显示生效目录 · /cd 严格切换）
    cmd_cd,
    cmd_pwd,
    # 2026-10-02（命令面收尾）：运行控制域（/sandbox 显示/切换 · /cancel 中断）
    cmd_cancel,
    cmd_sandbox,
)
from deeparche.product.orch.actions.cleanup import cmd_cleanup
from deeparche.product.orch.command_args import AUTH_COMMAND_HELP, SESSION_VIEWS
from deeparche.product.orch.command_completion import (
    COMPLETION_EXTENSION_KEY,
)
from deeparche.core.command_grammar import A, F, G, tokenize
from deeparche.product.tools.hot_reload_tool import register_reload_command


def _grammars() -> dict[str, object]:
    """业务命令的唯一 grammar 表（注册时按名字取；无第二套位次表）。"""
    from deeparche.core.sandbox import SANDBOX_MODES
    return {
        "/help": G(positionals=(A("command_names", name="command"),)),
        "/save": G(), "/cost": G(), "/compact": G(),
        "/checkpoint": G(positionals=(A("none", name="label",
                                        free_text=True),)),
        "/checkpoints": G(), "/new": G(), "/diff": G(),
        "/pwd": G(), "/cd": G(positionals=(A("paths", name="path",
                                               free_text=True, required=True),)),
        "/cancel": G(), "/tools": G(), "/notices": G(),
        "/sessions": G(
            subs={
                "list": G(
                    positionals=(A("session_views", name="view",
                                   choices=SESSION_VIEWS),),
                    flags=(F("--ids"),
                           F("--limit", takes_value=True,
                             value_free_text=True),
                           F("--cursor", takes_value=True,
                             value_free_text=True),
                           F("--tree"), F("--flat"))),
                "resume": G(
                    positionals=(A("session_views", name="view",
                                   choices=SESSION_VIEWS, required=True),
                                  A("sessions", name="session")),
                    flags=(F("--detach"), F("--promote"))),
                "show": G(
                    positionals=(A("sessions", name="session",
                                   required=True),),
                    flags=(F("--limit", takes_value=True,
                             value_free_text=True),)),
                "rename": G(positionals=(A("sessions", name="session",
                                            required=True),
                                         A("none", name="name",
                                           free_text=True, required=True))),
                "tag": G(positionals=(
                    A("sessions", name="session", required=True),
                    A("none", name="kind", choices=("main", "subagent"),
                      required=True))),
                "copy": G(positionals=(A("sessions", name="session"),),
                          flags=(F("--to", takes_value=True,
                                   value_source="workspaces", required=True),
                                 F("--move"))),
                "delete": G(positionals=(A("sessions", name="session",
                                            required=True),)),
                "fork": G(
                    subs={"event": G(positionals=(A(
                        "event_ids", name="event_id", required=True),))}),
                # scope-first（2026-12-07 PLAN-000402）：scope 是操作模式，
                # 必须先显式给出；旧 `event <id> <scope>` 顺序不再解析。
                "revert": G(
                    subs={
                        "status": G(),
                        "undo": G(positionals=(A("revert_undo", name="n"),)),
                        "context": G(
                            subs={
                                "event": G(positionals=(A(
                                    "event_ids", name="event_id",
                                    required=True),)),
                                "turn": G(positionals=(A(
                                    "revert_turn_counts", name="n",
                                    required=True),)),
                                "checkpoint": G(positionals=(A(
                                    "checkpoint_labels", name="label",
                                    required=True),)),
                            }, label_source="revert_args"),
                        "both": G(
                            subs={
                                "event": G(positionals=(A(
                                    "event_ids", name="event_id",
                                    required=True),)),
                                "turn": G(positionals=(A(
                                    "revert_turn_counts", name="n",
                                    required=True),)),
                                "checkpoint": G(positionals=(A(
                                    "checkpoint_labels", name="label",
                                    required=True),)),
                            }, label_source="revert_args"),
                        "files": G(
                            subs={
                                "event": G(positionals=(A(
                                    "event_ids", name="event_id",
                                    required=True),)),
                                "turn": G(positionals=(A(
                                    "revert_turn_counts", name="n",
                                    required=True),)),
                                "checkpoint": G(positionals=(A(
                                    "checkpoint_labels", name="label",
                                    required=True),)),
                            }, label_source="revert_args"),
                    }, label_source="revert_scopes"),
            }, label_source="sessions_args"),
        "/verbose": G(positionals=(A("onoff_status",),)),
        "/cost-display": G(positionals=(A("onoff_status",),)),
        "/max-turns": G(positionals=(A("max_turns_args",),)),
        "/name": G(positionals=(A("none", name="name", free_text=True),)),
        "/cleanup": G(
            subs={
                "status": G(flags=(F("--ids",
                                     exclusive_with_positionals=True),)),
                "preview": G(positionals=(A(
                    "cleanup_categories", required=True,
                    choices=(*CLEANUP_CATEGORIES, "all")),
                    A("cleanup_scopes", required=True))),
                "apply": G(positionals=(A(
                    "cleanup_categories", required=True,
                    choices=(*CLEANUP_CATEGORIES, "all")),
                    A("cleanup_scopes", required=True))),
                "restore": G(positionals=(A("cleanup_ops", required=True),)),
            }, label_source="cleanup_args"),
        "/auth": G(
            subs={
                "guide": G(), "status": G(), "help": G(),
                "reauth": G(positionals=(A("providers", required=True),)),
                "reconfigure": G(positionals=(A("providers", required=True),)),
            }, label_source="auth_args"),
        "/config": G(
            subs={
                "list": G(positionals=(A("config_sections"),)),
                "show": G(positionals=(A("config_keys", required=True),)),
                "set": G(positionals=(A("config_keys", required=True),
                                       A("none", name="value", free_text=True,
                                         required=True))),
                "unset": G(positionals=(A("config_keys", required=True),)),
                "backups": G(flags=(
                    F("--ids", exclusive_with_positionals=True),
                    F("--limit", takes_value=True, value_free_text=True),
                    F("--cursor", takes_value=True, value_free_text=True),
                )),
                "restore": G(positionals=(A("config_backups", required=True),)),
            },
            flags=(F("--file", takes_value=True,
                     value_source="config_file",
                     choices=("deeparche", "permissions")),),
            label_source="config_args"),
        "/approval": G(
            subs={
                "status": G(),
                "mode": G(positionals=(A(
                    "approval_mode_args",
                    choices=("full", "reviewer", "manual", "status", "reset")),)),
                "presenter": G(positionals=(A(
                    "approval_presenter_args",
                    choices=("auto", "local", "bus", "status", "reset")),)),
            }, label_source="approval_args"),
        "/pending": G(positionals=(A("approval_ids"),),
                      flags=(F("--ids",
                               exclusive_with_positionals=True),)),
        "/decide": G(positionals=(A("approval_ids", required=True),
                                   A("decide_words", required=True,
                                     choices=("allow", "deny", "remember",
                                              "允许", "拒绝", "记住"))),
                     flags=(F("--as", takes_value=True,
                              value_free_text=True),)),
        "/workspace": G(
            subs={
                "tree": G(
                    positionals=(A("none", name="n", free_text=True),),
                    flags=(F("--limit", takes_value=True,
                             value_free_text=True),
                           F("--cursor", takes_value=True,
                             value_free_text=True))),
                "list": G(flags=(F("--ids",
                                   exclusive_with_positionals=True),
                                 F("--limit", takes_value=True,
                                   value_free_text=True),
                                 F("--cursor", takes_value=True,
                                   value_free_text=True))),
                "add": G(positionals=(A("paths", name="path", free_text=True,
                                         required=False),)),
                "remove": G(positionals=(A("workspaces", required=True),)),
                "use": G(positionals=(A("workspaces", required=True),)),
                "rename": G(positionals=(A("workspaces", required=True),
                                          A("none", name="alias",
                                            free_text=True, required=True))),
            }, label_source="workspace_args"),
        "/agent": G(positionals=(A("agents"),)),
        "/thinking": G(positionals=(A("thinking_args"),)),
        "/provider": G(positionals=(A("providers"),)),
        "/model": G(positionals=(A("models"),)),
        "/sandbox": G(
            subs={"status": G(),
                  "mode": G(positionals=(A("sandbox_modes", required=True,
                                            choices=SANDBOX_MODES),))},
            label_source="sandbox_args"),
    }

# ============================================================
# 命令自有补全 active provider（OUT-000833）
# ============================================================
# active（当前生效候选）语义属于**命令持有者**：每个命令把自己的 provider
# 放进 `CommandDef.extensions`（固定产品命名空间）；resolver 只读当前 spec
# 的 extensions 并调用——runtime 不维护 command/source 名单，core 不解释本段。

def _completion_extensions(active: Callable[..., Any]) -> dict[str, Any]:
    """构造命令自有 completion 扩展（opaque 数据；core 不读取）。"""
    return {COMPLETION_EXTENSION_KEY: {"active": active}}


def _completion_state(context: Any) -> Any:
    """provider 的只读状态访问器；无上下文 = 无 active 数据。"""
    return getattr(context, "state", None) if context is not None else None


def _first_arg(text: str, command: str) -> str:
    """命令后第一个参数词（子命令判定；词法单源 = core tokenizer）。"""
    try:
        tokens = tokenize(str(text or ""))
    except Exception:                                      # noqa: BLE001
        return ""
    if (len(tokens) >= 2
            and str(tokens[0].value or "").lower()
            == str(command or "").lower()):
        return str(tokens[1].value or "").lower()
    return ""


def _active_approval(context: Any, command: str, source: str,
                     text: str = "") -> tuple[str, ...]:
    """`/approval` 两轴各自的当前值（mode / presenter 两个 source）。"""
    state = _completion_state(context)
    if state is None:
        return ()
    src = str(source or "")
    if src == "approval_mode_args":
        value = str(getattr(state, "approval_mode", "") or "")
    elif src == "approval_presenter_args":
        value = str(getattr(state, "approval_presenter", "") or "")
    else:
        return ()
    return (value,) if value else ()


def _active_provider_id(context: Any, command: str, source: str,
                        text: str = "") -> tuple[str, ...]:
    state = _completion_state(context)
    if state is None or str(source or "") != "providers":
        return ()
    value = str(getattr(state, "provider", "") or "")
    return (value,) if value else ()


def _active_model(context: Any, command: str, source: str,
                  text: str = "") -> tuple[str, ...]:
    state = _completion_state(context)
    if state is None or str(source or "") != "models":
        return ()
    value = str(getattr(state, "model", "") or "")
    return (value,) if value else ()


def _active_agent(context: Any, command: str, source: str,
                  text: str = "") -> tuple[str, ...]:
    state = _completion_state(context)
    if state is None or str(source or "") != "agents":
        return ()
    value = str(getattr(state, "agent", "") or "")
    return (value,) if value else ()


def _active_thinking(context: Any, command: str, source: str,
                     text: str = "") -> tuple[str, ...]:
    state = _completion_state(context)
    if state is None or str(source or "") != "thinking_args":
        return ()
    current = getattr(state, "thinking", None)
    if not current:
        return ()
    enabled, effort = current
    effort = str(effort or "")
    return (effort,) if enabled and effort else ()


def _active_sandbox_mode(context: Any, command: str, source: str,
                         text: str = "") -> tuple[str, ...]:
    state = _completion_state(context)
    if state is None or str(source or "") != "sandbox_modes":
        return ()
    value = str(getattr(state, "sandbox_mode", "") or "")
    return (value,) if value else ()


def _active_workspace(context: Any, command: str, source: str,
                      text: str = "") -> tuple[str, ...]:
    """`/workspace use` 才标当前工作环境；remove/rename 是操作目标。"""
    state = _completion_state(context)
    if state is None or str(source or "") != "workspaces":
        return ()
    if _first_arg(text, command) != "use":
        return ()
    from deeparche.product.orch.workspaces import normalize_path
    value = normalize_path(str(getattr(state, "work_dir", "") or ""))
    return (value,) if value else ()


def _active_verbose(context: Any, command: str, source: str,
                    text: str = "") -> tuple[str, ...]:
    state = _completion_state(context)
    if state is None or str(source or "") != "onoff_status":
        return ()
    return ("on" if bool(getattr(state, "verbose", False)) else "off",)


def _active_cost_display(context: Any, command: str, source: str,
                         text: str = "") -> tuple[str, ...]:
    state = _completion_state(context)
    if state is None or str(source or "") != "onoff_status":
        return ()
    enabled = bool(getattr(state, "cost_display", True))
    return ("on" if enabled else "off",)


# ============================================================
# 注册入口（装配——业务命令注册到 ToolRegistry）
# ============================================================

def command_context_from(
    assembly: Any,
    *,
    session_mgr: Any,
    emit: Callable[[str, str], Any] | None = None,
    confirm: Callable[[str], bool] | None = None,
    select: Callable[[str, Any], Any] | None = None,
    render_history: Callable[[list[dict]], Any] | None = None,
    **overrides: Any,
) -> CommandContext:
    """从装配结果桥接命令上下文（2026-08-15 四层审计 P2-2）。

    第三方展示构造 CommandContext 的官方路径——此前需手工填 ~20 个
    运行引用字段（AssemblyResult 与 CommandContext 无桥接——审计外部
    组装实验多次 API 误用的根源）。本工厂填充标准映射；展示特有字段
    （args/runtime/history/media_exts/模型显式契约等）经 **overrides
    覆盖。

    Args:
        assembly: assemble_session() 的 AssemblyResult（19 字段公开面）
        session_mgr: FileSessionStore（/sessions /save 数据源）
        emit: 反馈回调 (text, level) -> None（不注入则反馈丢弃）
        confirm: 审批确认回调 -> bool（不注入恒 False——安全默认）
        select: 选择器回调（不注入返回 None）
        render_history: 历史渲染回调（不注入无渲染）
        **overrides: 展示特有字段覆盖（键名 = CommandContext 字段名）

    Returns:
        可直接分发的 CommandContext
    """
    _scoped = getattr(getattr(assembly, "components", None), "tools", None)
    if _scoped is None:
        _scoped = assembly.tools
    # 延迟物化状态：Central 派生（新装配无 journal ⇒ pending；resume/对话后
    # 有 journal ⇒ 非 pending）。CLI/--exec/API 不各自判断。
    _pending = (getattr(getattr(assembly, "context", None),
                        "event_journal", None) is None)
    _overrides = dict(overrides)
    _overrides.setdefault(
        "writer_owner", str(getattr(assembly, "writer_owner", "") or ""))
    return CommandContext(
        loop=assembly.loop,
        context=assembly.context,
        # M1.2d：会话所有权边界随装配结果进入命令面（/sessions resume 重绑 approval）
        scope=getattr(assembly, "scope", None),
        session=assembly.session,
        components=assembly.components,
        # 0.50.0 Phase 3：命令面消费 scoped registry（master 只是定义池/
        # 诊断面，不再作为命令/能力消费源）。components.tools 跟随当前
        # /agent、/sessions resume、/new 的 scoped 重建。
        master_tools=_scoped,
        hot_reload_ref=getattr(assembly, "hot_reload_ref", None),
        tools=_scoped,
        cost_tracker=assembly.cost_tracker,
        session_mgr=session_mgr,
        background_runner=assembly.background_runner,
        subagent_mgr=assembly.subagent_mgr,
        agent_presets=assembly.agent_presets,
        default_preset=assembly.default_preset,
        start_preset=assembly.start_preset,
        agent_prompt_text=assembly.agent_prompt_text,
        # 0.45.8：未合并的全局 [prompts]（/agent 切换 order 的底）
        global_prompts=getattr(assembly, "global_prompts", {}) or {},
        subagent_configs=assembly.subagent_configs,
        subagent_policy=assembly.subagent_policy,
        # P2 2026-09-16：工作区基准随装配（命令层路径基准单源）
        work_dir=getattr(assembly, "work_dir", "") or "",
        # 2026-08-15（启动事故修复）：messages_log **不设基参**——展示层
        # 持有会话日志的共享列表，必须经 overrides 传入（基参 + overrides
        # 同名 = TypeError"multiple values"——main() 启动即崩）。dataclass
        # 默认 default_factory=list 兜底第三方展示的独立用法。
        current_session_id=assembly.current_session_id,
        pending_session=_pending,
        emit=emit or (lambda text, level="info": None),
        _confirm_impl=confirm or (lambda prompt, command, args: False),
        select=select or (lambda title, options: None),
        render_history=render_history or (lambda msgs: None),
        **_overrides,
    )


#: 会话生命周期/退出命令：不把旧 pending 空会话落盘（产品层语义）。
_LIFECYCLE_COMMANDS = frozenset({
    "/new", "/cd", "/quit", "/exit", "/q", "/clear",
})


def _is_lifecycle_command(spec: Any, arg: str) -> bool:
    """命令是否属于会话生命周期/退出（产品命令分发层唯一判据）。

    `/workspace use` 与 `/sessions resume` 是同一生命周期的子命令入口：
    前者切换工作区（重装配 + 新会话），后者接续既有 durable 会话——
    两者都不得 materialize 当前 pending 空会话。
    """
    name = str(getattr(spec, "name", "") or "")
    if name in _LIFECYCLE_COMMANDS:
        return True
    head = (str(arg or "").split() or [""])[0].lower()
    if name == "/workspace":
        return head == "use"
    if name == "/sessions":
        return head == "resume"
    return False


def dispatch_command(ctx: Any, spec: Any, text: str, *,
                     after_sync: Callable[[Any], None] | None = None):
    """分发已命中的业务命令（单源宿主，2026-11-07 OUT-000142）。

    调用方已通过 registry 命中 `spec`；本函数只填上下文、调用
    `orch.command_audit.run_command` 单源入口，并在调用后执行可选同步钩子。
    不查注册表、不捕获异常、不做展示——这些仍由调用方决定。

    2026-12-05：非生命周期命令成功后，若上下文仍是 pending 新会话，经
    产品层唯一 `materialize_pending_session` 建立事件真源 + 索引；命令
    自身已 save_session 的路径在内层完成物化（此处 no-op）。生命周期/
    退出命令保持 pending（旧空会话不落盘）。
    """
    stripped = text.lstrip()
    arg = stripped[len(spec.name):].strip()
    ctx.command_name = spec.name
    ctx.command_arg = arg
    from deeparche.product.orch.command_audit import run_command
    result = run_command(ctx, spec, arg)
    if after_sync is not None:
        after_sync(ctx)
    if (bool(getattr(result, "ok", False))
            and not _is_lifecycle_command(spec, arg)):
        from deeparche.product.orch.actions.base import (
            materialize_pending_session,
        )
        materialize_pending_session(ctx)
    return result


def register_commands(registry: ToolRegistry) -> None:
    """注册全部业务命令（2026-08-25——CommandDef 注册——ToolRegistry 统一）。

    2026-08-25（分离注册重建）：命令数据结构下沉 core（CommandDef）——
    本函数只做业务命令装配（add_command）——能力命令（/tools /skills
    /persistent /mcp /subagent）由 builtin 注册函数合一注册——
    同一注册表——无优先级概念（同名冲突 = 装配顺序决定——固定顺序）。
    2026-08-26：handler 实现引用 orch/actions.py（re-export 别名）。
    """
    grammars = _grammars()
    # 子菜单补全（2026-10-17）：`/help <命令>` 单命令详情——位 0 候选源
    # `command_names`（**动态源**，数据即注册表自身 ⇒ 零新数据源）。
    registry.add_command(CommandDef(
        "/help", "列出全部命令（注册表单源）；/help <命令> 看单条详情与参数候选",
        cmd_help, grammar=grammars["/help"]))
    registry.add_command(CommandDef("/save", "保存会话", cmd_save, grammar=grammars["/save"]))
    # 子命令补全（2026-10-12）：`sessions_args` 词表在 `product/orch/command_args.py`
    # （**唯一候选源**）——注意与 `sessions`（动态会话 id 列表）是两个源。
    # 位次声明：`/sessions resume` 第一位置必须是视图（main|subagent|all），
    # id 只在视图后；`show` 位 0 = 会话 id。
    registry.add_command(CommandDef(
        "/sessions",
        "会话：list [main|subagent|all] [--limit N] [--cursor C] "
        "[--tree|--flat] [--ids] | "
        "resume <main|subagent|all> [<完整id>] [--detach|--promote] | "
        "show <完整id> [--limit N] | rename <完整id> <名称> | "
        "tag <完整id> <main|subagent> | "
        "copy [<完整id>] --to <工作区> [--move] | delete <完整id> | "
        "fork [event <user_event_id>] | "
        "revert status | undo [n|all] | "
        "revert <context|both|files> event <user_event_id> | "
        "revert <context|both|files> turn <n> | "
        "revert <context|both|files> checkpoint <label>"
        "（event=user turn start；checkpoint=保存点；"
        "n 常用 1/2/3/4/5；all=全部；scope 必填且在最前）",
        cmd_sessions, grammar=grammars["/sessions"]))
    registry.add_command(CommandDef("/cost", "显示成本统计", cmd_cost, grammar=grammars["/cost"]))
    # 2026-10-17（本地命令收编）：`/verbose` 与 `/cost-display` 自 CLI REPL
    # 本地分支收进注册表——它们改的是**运行期可观测状态**（不是纯 CLI 呈现）
    # ⇒ 走命令单源（`run_command`）⇒ **自动进审计**（此前本地分支零记录）。
    registry.add_command(CommandDef(
        "/verbose", "明细显示开关：/verbose [on|off|status]（无参 = 切换）",
        cmd_verbose, grammar=grammars["/verbose"],
        extensions=_completion_extensions(_active_verbose)))
    registry.add_command(CommandDef(
        "/cost-display", "成本显示开关：/cost-display [on|off|status]（无参 = 切换）",
        cmd_cost_display, grammar=grammars["/cost-display"],
        extensions=_completion_extensions(_active_cost_display)))
    # 子菜单补全（2026-10-17）：位 0 = `max_turns_args`（**固定词表**）。
    # 守卫硬要求（`scripts/check_command_completion.py` 第 3 类）：固定词表的
    # 每个候选值必须**逐字**出现在命令 help 里 ⇒ help 必须含 `0` `10` `20` `50`
    # `100` 五个字面。**行为不变**：候选只是提示——仍接受任意非负整数
    # （`0` = 不限制，见 `cmd_max_turns`）。
    registry.add_command(CommandDef(
        "/max-turns", "设置本会话最大轮次 <N>（0 = 不限制；常用 0/10/20/50/100）",
        cmd_max_turns, grammar=grammars["/max-turns"]))
    # 位次声明（2026-10-17 落源）：位 0 = 会话 id（复用 `sessions` 动态源——
    # CLI 侧同一 TTL 缓存）；位 1 = 自由文本名称（显式 `""`
    # = 无候选）。⚠ 位 0 候选**仅提示不约束**：`/name <名称>` 仍可输任意名称。
    registry.add_command(CommandDef(
        "/name",
        "给当前会话命名：/name <名称>（指定会话用 /sessions rename；"
        "名称可任意，含空格请加引号）",
        cmd_name, grammar=grammars["/name"]))
    registry.add_command(CommandDef("/compact", "立即压缩上下文", cmd_compact, grammar=grammars["/compact"]))
    # PLAN-000073 / PLAN-000429：请求投影历史清理（固定位置子命令；
    # op-id 第一版手动复制）。help 必须逐字含固定候选值
    # （check_command_completion.py 守卫）：status/preview/apply/restore ·
    # media/tool_results/all · before_current/older_than:12；
    # reasoning 是能力类别，是否可执行以 [context.cleanup].manual_categories 为准。
    registry.add_command(CommandDef(
        "/cleanup",
        "上下文清理：status [--ids] | preview <media|tool_results|all> "
        "<before_current|older_than:N（示例 older_than:12）> | apply ... | "
        "restore <op-id>（只改模型请求投影，不改 EventLog 原文；"
        "能力含 reasoning，可用类别以 [context.cleanup].manual_categories "
        "为准，all = 当前手动类别）",
        cmd_cleanup,
        grammar=grammars["/cleanup"]))
    registry.add_command(CommandDef(
        "/auth", AUTH_COMMAND_HELP, cmd_auth,
        grammar=grammars["/auth"]))
    registry.add_command(CommandDef(
        "/config",
        "显示当前配置（list/show/set/unset/backups [--ids] [--limit N] "
        "[--cursor C]/restore；"
        "flag：--file deeparche|permissions；"
        "list packages = 包目录/来源/状态；restore 备份不存在 = 用户错误）",
        cmd_config,
        grammar=grammars["/config"]))
    registry.add_command(CommandDef("/checkpoint", "记录代码检查点（git 快照仓库）", cmd_checkpoint, grammar=grammars["/checkpoint"]))
    registry.add_command(CommandDef("/checkpoints", "列出全部检查点", cmd_checkpoints, grammar=grammars["/checkpoints"]))
    registry.add_command(CommandDef("/new", "开始新对话（原会话保留，上下文重置）", cmd_new, grammar=grammars["/new"]))
    registry.add_command(CommandDef("/diff", "查看最近变更 diff（git unified diff）", cmd_diff, grammar=grammars["/diff"]))
    # 2026-09-29：审批模式（完全权限 / reviewer 模型自动 / 人工）——CLI 与
    # 服务面同源（此前两侧都无入口，只能改 permissions.toml）
    registry.add_command(CommandDef(
        "/approval",
        "审批两轴：status | mode <full|reviewer|manual|status|reset>（谁判）| "
        "presenter <auto|local|bus|status|reset>（怎么问）",
        cmd_approval,
        grammar=grammars["/approval"],
        extensions=_completion_extensions(_active_approval)))
    # T3-P1（2026-10-10）：审批的**命令式展示面**——非 TTY 场景下由
    # 用户 / 主代理 / 其他 agent 经命令作答（与飞书卡片同一决策总线）。
    # 局部 import：与 cmd_approval 内 `from … import approval_modes` 同一习惯。
    from deeparche.product.orch.approval_command import cmd_decide, cmd_pending
    # 位次声明（2026-10-17 落源）：第 0 位 = 待批 id——数据来自**审批总线**
    # `FileApprovalBus.list_pending()`（与 `/pending` 同一数据面；CLI 经
    # `approval_ids_getter` 注入，见 `cli/repl`）。此前留 `none` 占位（＝承认
    # 该位有候选概念却选择不给）⇒ 用户只能靠 `/pending` 抄 id。
    registry.add_command(CommandDef("/pending",
                                      "列出待批审批（跨进程总线）；/pending [<id> | --ids]",
                                      cmd_pending,
                                      grammar=grammars["/pending"]))
    # 位次声明（2026-10-12 泛化）：第 0 位 = 待批 id（动态——同上）；第 1 位 =
    # 作答枚举（固定词表；其字面须出现在 help 里——`allow|deny|remember` 已含）。
    registry.add_command(CommandDef(
        "/decide",
        "审批作答：/decide <id> allow|deny|remember [--as <agent-id>]",
        cmd_decide, grammar=grammars["/decide"]))
    # 注：`/goal`（P3 全局目标）**不在本表**——它是**能力命令**，由 goal pack
    # （`product/tools/packs/goal/`）在自己的 `register()` 里与工具**同源注册**
    # （与 `/skills` `/mcp` 同族：能力面的用户通道由能力面持有；注册函数合一产出
    # ToolDef + CommandDef——见 core/tools.py 的能力双通道说明）。
    # 2026-09-29：工作区登记（用户点名"CLI 缺把当前路径加入工作区"）——
    # 与服务面共享同一注册表（product/orch/workspaces.py）
    # 位次声明：第 1 位 = 已登记工作区（动态源 `workspaces`——数据由补全器用 work_dir
    # 经 `workspaces.entries_for()` 读取；`add` 的路径自由输入时也能从此选已有条目）。
    registry.add_command(CommandDef("/workspace", "工作区登记（tree/list [--ids] [--limit N] [--cursor C]/add [路径]/remove/use/rename；add 缺省 = 当前工作目录）", cmd_workspace, grammar=grammars["/workspace"],
                                     extensions=_completion_extensions(
                                         _active_workspace)))
    # 2026-10-01（命令面补全·第 2 步）：目录域——`/pwd` 显示**生效**目录 + 命中工作区；
    # `/cd` 严格切换（未登记目录拒绝；生效走运行时 reload_workspace 单源——重装配 + 新会话）
    registry.add_command(CommandDef("/pwd", "显示生效工作目录 + 命中的工作区", cmd_pwd, grammar=grammars["/pwd"]))
    registry.add_command(CommandDef("/cd", "/cd <路径>：切换工作目录（未登记目录需先 /workspace add）", cmd_cd, grammar=grammars["/cd"]))
    registry.add_command(CommandDef("/agent", "切换智能体预设", cmd_agent, grammar=grammars["/agent"],
                                     extensions=_completion_extensions(
                                         _active_agent)))
    registry.add_command(CommandDef("/thinking", "切换思考深度（无参循环/带参指定）", cmd_thinking, grammar=grammars["/thinking"],
                                     extensions=_completion_extensions(
                                         _active_thinking)))
    registry.add_command(CommandDef("/provider", "切换供应商", cmd_provider, grammar=grammars["/provider"],
                                     extensions=_completion_extensions(
                                         _active_provider_id)))
    registry.add_command(CommandDef("/model", "切换模型", cmd_model, grammar=grammars["/model"],
                                     extensions=_completion_extensions(
                                         _active_model)))
    # help 的模式清单从取值集**派生**（单源 = core.sandbox.SANDBOX_MODES——
    # OUT-000240 收口；此前补全词表手写 3 项、实际 5 项，漂移过）。
    from deeparche.core.sandbox import SANDBOX_MODES
    registry.add_command(CommandDef(
        "/sandbox",
        f"沙箱：status（状态）| mode <{'|'.join(SANDBOX_MODES)}>"
        "（切换并写回 [sandbox].mode）",
        cmd_sandbox,
        grammar=grammars["/sandbox"],
        extensions=_completion_extensions(_active_sandbox_mode)))
    registry.add_command(CommandDef("/cancel", "中断当前回合（与 Ctrl+C 同源）", cmd_cancel, grammar=grammars["/cancel"]))
    # `/reload`：全局 always-on（P4 2026-12-02——D7）。
    # 不放进 `product:hot_reload` pack commands：`product_packs=false` 或
    # `[tools.policy]` 排除该包时，工具消失但命令仍可用。
    register_reload_command(registry)
    # 对话结束命令标记（REPL 命令处理后打印成本状态——2026-08-17）：
    # /new 由 handler 标记；/sessions fork 成功时经 ctx._needs_post_cost
    # 标记（同一 /sessions handler 不整体标记——resume/sessions revert 的逐轮 cost
    # 已随 _replay_history 渲染内嵌）。
    cmd_new._needs_post_cost = True
