"""命令基础——反馈级别 + 命令上下文 + resume/落盘原语。

S3 2026-09-12 自 actions.py 拆分（产品编排·按域单源）：被各命令域共用的
类型与基础原语——
- L_*：命令反馈级别（展示层着色映射；product.api.commands re-export）
- CommandContext：命令执行上下文（展示层构造一次）
- rebuild_context_for_resume：resume 核心恢复（展示无关）
- save_session：统一落盘入口（字段一致性保证）
"""

from __future__ import annotations

from deeparche.core.command_grammar import CommandResult

import copy
import os
import warnings
from dataclasses import dataclass
from dataclasses import field
from typing import Any
from typing import Callable

# 默认值单源（A2②/A2③ 2026-10-16）：本模块此前自带 2048 与 0.5/0.8/0.9/16384
# 字面量（与 `builtin/limits.py` / `core/compaction.py` 双源）。
from deeparche.builtin.limits import ToolLimits
# 候选域（固定词表源）——`/help <命令>` 的详情段要列候选值。
# 2026-10-17：改**模块级导入**（此前经 `sys.modules` 探测，只有补全器恰好
# 装载过 `command_args` 时才列得出值 ⇒ 同一命令在不同会话里输出不一样）。
# 无环：`command_args` 模块级只 import `typing`（其 `actions.helpers` 依赖在
# 函数内惰性导入）⇒ 本模块导入它是单向的。
from deeparche.product.orch.command_args import STATIC_ARGS
from deeparche.core.compaction import (
    DEFAULT_FORCE_RATIO,
    DEFAULT_HARD_RATIO,
    DEFAULT_SOFT_RATIO,
    DEFAULT_TAIL_TOKENS,
)


# 反馈级别（展示层着色映射：ok=绿 warn=黄 err=红 dim=暗淡 info=默认）
L_OK = "ok"
L_WARN = "warn"
L_ERR = "err"
L_DIM = "dim"
L_INFO = "info"


def require_writer_owner(ctx: Any) -> str:
    """从命令上下文取显式 root owner；缺失 fail-visible（不默认生成）。"""
    owner = str(getattr(ctx, "writer_owner", "") or "").strip()
    if not owner:
        raise RuntimeError(
            "缺少运行实例 writer owner（root owner）——无法执行会话写租约"
            "操作；请由活根运行实例注入 writer_owner")
    return owner


@dataclass
class CommandContext:
    """命令执行上下文——会话级可变状态容器（展示层构造一次）。

    字段分组（2026-08-06 文档化——第三展示接入按组提供）：
    - 运行引用：AssemblyResult 派生（loop/context/session/components/...）
    - 可变状态：命令修改、REPL 每轮读取（tools/messages_log/...）
    - 模型/参数显式契约：展示层从自身 args 提取（model/provider/thinking/...）
    - 展示注入：emit/confirm/select/render_history（渲染与交互回调——展示层零依赖）

    两类属性：
    - 运行引用：AssemblyResult 派生（loop/context/session/components/...）
    - 展示注入：emit/confirm/select（渲染与交互由展示层提供——展示层零依赖）

    可变状态（命令修改、REPL 每轮读取——唯一真源）：
    request_run / tools / messages_log /
    current_session_id / start_preset / agent_prompt_text /
    cost_display / file_context / thinking_effort
    """

    # ---- 运行引用（展示层构造——AssemblyResult + 展示补充） ----
    loop: Any = None
    context: Any = None
    scope: Any = None              # M1.2d：会话 SessionScope（resume 重绑 approval）
    session: Any = None
    components: Any = None
    master_tools: Any = None
    #: hot-reload 运行期句柄（catalog/components/loop/master）；/sessions resume /new
    #: 等换 loop 的命令必须重绑到该共享容器。
    hot_reload_ref: Any = None
    tools: Any = None                 # 当前视图（命令切换后更新）
    cost_tracker: Any = None
    session_mgr: Any = None
    #: 活根运行实例 root owner（会话写租约归属；由展示/服务面根运行实例注入）。
    writer_owner: str = ""
    background_runner: Any = None
    subagent_mgr: Any = None
    agent_presets: dict = field(default_factory=dict)
    # 预设目录显式声明（2026-08-16 发现机制明确化——toml [agents]
    # directories；/agent 刷新发现时透传）
    agents_dirs: list = field(default_factory=list)
    # [agents].directories replace → 刷新发现不追加 project/user/builtin
    agents_include_defaults: bool = True
    default_preset: Any = None
    start_preset: Any = None
    agent_prompt_text: str = ""
    providers: dict = field(default_factory=dict)
    active_spec: Any = None
    args: Any = None
    runtime: Any = None
    # 工作区切换的能力钩子（2026-10-15 语义升级——**重装配 + 新会话**）：
    # `product.orch.reload.reload_workspace` 的**已绑定实例**——由各面在装配期
    # 注入（**单点**：CLI 在 `cli/main.py` 的 command_ctx 构造处 / 服务面在
    # `ProductRuntime.command_context`）。序列（归一化 / 信任门禁 / 幂等 /
    # 结果契约）**单源**在 `product/orch/reload.py`；无此钩子的面 ⇒ `/cd`、
    # `/workspace use` **可见拒绝**（绝不静默 no-op）。
    reload_workspace: Any = None
    # 运行时切换沙箱的钩子（2026-10-02 `/sandbox`——与 reload_workspace 同构：
    # 重建沙箱 + 工具面同名幂等重注册；无钩子的面可见拒绝）。
    rebind_sandbox: Any = None
    # 当前沙箱模式（启动装配回填；`/sandbox mode <模式>` 切换后同步）。
    sandbox_mode: str = ""
    # 当前执行器对象（启动装配回填；切换后同步——`/sandbox status` 的
    # requested/effective 真源；None = shell 直连）。
    sandbox_runner: Any = None
    # 生效执行器名（钩子只回传名称时兜底；有对象时以对象派生为准）。
    sandbox_effective: str = ""
    # 模式来源（`[sandbox].mode` / fallback / 运行期命令）。
    sandbox_source: str = ""
    history: Any = None
    #: 产品展示命令可见性策略（`CommandVisibilityPolicy`；None = 默认 both）。
    #: 只由展示/命令面消费——不进入事件、模型上下文或审计。
    command_visibility: Any = None
    # 会话工作区基准（P2 2026-09-16——命令层路径基准；CLI 上 ≡ cwd；
    # 空 = 调用方未提供——命令内回退 os.getcwd()）
    work_dir: str = ""
    subagent_configs: dict = field(default_factory=dict)
    subagent_policy: dict = field(default_factory=dict)
    prompts_cfg: dict = field(default_factory=dict)
    #: 0.45.8：未合并的全局 `[prompts]`（/agent 切换的 order/底值——防串味）
    global_prompts: dict = field(default_factory=dict)
    toml_config: dict = field(default_factory=dict)
    cost_presets: Any = None

    # ---- 可变状态（命令修改——REPL/展示层读取） ----
    # persistent 阈值（2026-08-24——[tools.persistent] max_tokens——用户管理
    # persistent 成本——超限锚点化）。默认值**单源** = `builtin/limits.py` 的
    # `ToolLimits.persistent_max_tokens`（2026-10-19 起出厂 8192，可配）——A2② 2026-10-16：
    # 此前此处自带 2048 字面量（双源）。装配方（CLI `_build_command_ctx`）仍
    # 显式注入解析后的生效值；本默认仅为"未注入"的构造面兜底（同值）。
    persistent_max_tokens: int = ToolLimits().persistent_max_tokens
    messages_log: list[dict] = field(default_factory=list)
    current_session_id: str = ""
    #: 延迟物化（产品层单源）：True = 新会话（启动 /new /cd）只有内存 Context，
    #: 尚未创建 events.jsonl / session.json / lock；第一次非生命周期命令成功后
    #: 由产品命令分发层 materialize，首次对话由 run_turn 的通用 ensure 落盘。
    #: 不进入平台层——core/orch 不认识该字段。
    pending_session: bool = False
    cost_display: bool = False
    thinking_effort: str | None = None
    # 命令请求驱动一轮运行（2026-08-15）：命令处理后 REPL 读取本字段——
    # 非 None 即以此消息代替本次输入执行一轮；消费后置回 None
    request_run: str | None = None
    #: 命令是否由用户显式取消（确认/选择被拒）——`ok=True` 不等于换了会话。
    cancelled: bool = False

    # ---- 模型/参数显式契约（2026-08-05 审计收敛——替代命令直接访问
    # ctx.args.*（隐式 duck-typing——TUI 等第三展示因 args 形状不匹配崩溃）。
    # 展示层构造时从自身 args 提取填入；命令读写走本字段——
    # 命令不再依赖 args 的具体形状）----
    model: str = ""                 # 当前模型（/provider /model /sessions resume 修改）
    provider: str = ""              # 当前供应商 id（/provider /model 修改）
    thinking: bool = True           # 思考开关（/thinking 修改）
    max_output_tokens: int | None = None   # 输出上限（模型级）
    context_window: int | None = None      # 上下文窗口（模型级）
    media_exts: frozenset | None = None    # 媒体扩展名（能力集）
    history_max: int = 50                  # 历史保留条数（/config 显示）
    # 压缩四项（/config 显示用）——A2③ 2026-10-16：默认值**单源** =
    # `core/compaction.py` 模块级 `DEFAULT_*`（此前此处自带字面量副本）；
    # 展示侧另读真源 `components.compaction`（见 `session.cmd_config`）。
    compact_soft: float = DEFAULT_SOFT_RATIO
    compact_hard: float = DEFAULT_HARD_RATIO
    compact_force: float = DEFAULT_FORCE_RATIO
    compact_tail: int = DEFAULT_TAIL_TOKENS
    verbose: bool = False                  # 详细模式（/config 显示）

    # ---- 展示特有（本地命令表——CLI 注入；/help 合并展示用） ----
    # R4/P2 2026-09-25：/help 入注册表（三端同源）；CLI 本地命令表经本字段
    # 注入——/help 输出 = 注册表 + 本地段（服务面/--exec 无本地段）
    local_commands: dict = field(default_factory=dict)

    # ---- 当前命令（**由分发点单源设置**——不在各 handler 里手写命令名）----
    # 为什么需要（2026-10-17 工具/命令对齐）：命令确认（`ctx.confirm`）的载荷要
    # 与工具审批对齐——工具审批带"工具名 + 参数 + 风险 + 原因"，命令确认带
    # "命令名 + 参数 + 那句问句"。**唯一知道"我在执行哪条命令、原始参数是什么"
    # 的是分发点**（它持有 `spec.name` 与 `arg_str`）；若让 7 个 handler 各自
    # 手写命令名，命令一改名就漂移（双源）。
    command_name: str = ""     # 如 "/revert"（分发点写入）
    command_arg: str = ""      # 原始参数串（如 "both 1"）
    #: 分发点按唯一 grammar 解析出的 typed 参数（handler 只读；不改语法）。
    parsed_args: Any = None
    #: 最近一次命令结果（CommandResult；CLI --exec / 服务面可读）。
    last_command_result: Any = None

    # ---- 展示注入（渲染与交互回调） ----
    emit: Callable = staticmethod(lambda text, level="info": None)  # (text, level)
    # 展示层的**确认实现**：`(prompt, command, args) -> bool`。命令层只调
    # `confirm()` 方法（见下）——由它补上当前命令上下文（**载荷对齐**）。
    _confirm_impl: Callable = staticmethod(
        lambda prompt, command, args: False)
    select: Callable = staticmethod(lambda title, options: None)    # -> value|None
    # (messages, cost_rows=None) -> None：revert/恢复 后重放对话（展示层
    # 渲染；cost_rows 2026-08-17——命令层预计算的逐轮成本行——展示层渲染
    # 每轮内容后紧跟该轮 cost 行——旧签名单参回调兼容）
    render_history: Callable = staticmethod(lambda messages: None)

    def confirm(self, prompt: str) -> bool:
        """命令确认（**自动带当前命令名与参数**——分发点设置，handler 不手写）。

        与工具审批**载荷对齐**（2026-10-17）：决策方（人 / 主代理 / 其他 agent）
        在 `/pending` 或 TTY 面板里看到的两类请求**同构**——工具审批是
        "工具 + 参数 + 风险 + 原因"，命令确认是"命令 + 参数 + 那句问句"。

        `[approval].command_confirmation` 是命令确认的**唯一全局开关**
        （单源读取：`product/orch/approval.py::command_confirmation_enabled`）：
        - `true`（默认）：交给展示层注入的 `_confirm_impl`（CLI 弹窗 /
          飞书卡片 / 自建前端）——怎么问不变；
        - `false`：直接放行（不调用 `_confirm_impl`、不发布总线、不等待），
          TTY / 非 TTY / `--exec` / `--task` / 服务面 / 渠道一致。

        职责分离：本方法是**唯一门禁**；渠道只实现展示，不读取该配置。
        """
        from deeparche.product.orch.approval import (
            command_confirmation_enabled,
        )
        if not command_confirmation_enabled(self.work_dir or os.getcwd()):
            return True
        return bool(self._confirm_impl(prompt, self.command_name,
                                       self.command_arg))


def _static_args_table() -> dict:
    """固定词表源表（`command_args.STATIC_ARGS`——候选域**单源**）。

    2026-10-17：改为模块级导入后恒可得（此前经 `sys.modules` 探测 ⇒ 只有
    补全器恰好装载过候选域时才列得出候选值，表现为"同一命令在不同会话里
    输出不一样"）。本函数保留为**取用点**——`/help` 详情段与候选域之间
    只此一处，日后换源只改这里。
    """
    return dict(STATIC_ARGS)


def _candidate_text(value: str, label: str) -> str:
    """候选的展示文本（`label` 已含 `value` 时不重复打——label 即展示名）。

    本项目 `STATIC_ARGS` 的约定：`label` 是给用户看的名字，通常形如
    `0（不限制）` / `full（完全权限·不审批）` ⇒ 直打 label 已是"值 + 说明"；
    仅当 label 不含 value（如 `10`）时才补成 `value（label）`——避免读出
    `0（0（不限制））` 这种自我复读。
    """
    return label if value in label else f"{value}（{label}）"


def _arg_source_lines(spec: Any) -> list[str]:
    """某命令的**参数候选清单**（`/help <命令>` 的详情段）。

    数据来自唯一 grammar（子命令/位置参数/flag）+ 固定词表 `STATIC_ARGS`；
    不新增候选表、不新增数据查询。动态源只报源名。
    """
    grammar = getattr(spec, "grammar", None)
    if grammar is None:
        return ["    （无参数候选）"]
    static = _static_args_table()
    out: list[str] = []

    def walk(node: Any, prefix: tuple[str, ...], depth: int) -> None:
        pad = "    " + "  " * depth
        if node.subcommands:
            subs = " | ".join(node.subcommands)
            out.append(f"{pad}子命令：{subs}")
            for name, child in node.subcommands.items():
                walk(child, prefix + (name,), depth + 1)
        scope = f"{' / '.join(prefix)} · " if prefix else ""
        for index, arg in enumerate(node.positionals):
            source = str(arg.source or "")
            if arg.free_text or source in ("", "none"):
                # 必填自由文本位按 grammar 单一源显示 `<name>`——required 只在
                # grammar 声明，不另写占位表。
                label = (f"<{arg.name}>（自由文本）" if arg.required
                         else "自由文本")
                out.append(f"{pad}{scope}第 {index} 位 · {label}")
                continue
            items = static.get(source)
            if items:
                cands = "  ".join(_candidate_text(str(v), str(lab))
                                  for v, lab, _footer in items)
                out.append(f"{pad}{scope}第 {index} 位 · {source}"
                           f"（固定词表）：{cands}")
            else:
                out.append(f"{pad}{scope}第 {index} 位 · {source}"
                           "（动态——候选随运行期数据）")
        for flag in node.flags.values():
            if flag.takes_value:
                source = flag.value_source or "自由文本"
                out.append(f"{pad}{scope}{flag.name} <{source}>")
            else:
                out.append(f"{pad}{scope}{flag.name}")

    walk(grammar, (), 0)
    return out or ["    （无参数候选）"]


def _help_one(ctx: CommandContext, raw_name: str) -> CommandResult:
    """`/help <命令名>` —— 单命令详情（help 行 + 参数候选清单）。

    命令名**带不带 `/` 都接受**（Tab 补全给的是带 `/` 的，手打常不带）。
    查找面 = 注册表 → 本地命令表（`ctx.local_commands`，与 `/help` 全量段
    **同一份清单**）；都不命中 ⇒ 可见提示（不静默）。
    """
    name = raw_name if raw_name.startswith("/") else f"/{raw_name}"
    # 0.50.0 Phase 4（D26）：命令面读当前 scoped registry（master 只是定义池）。
    reg = getattr(ctx, "tools", None) or getattr(ctx, "master_tools", None)
    spec = reg.find_command(name) if reg is not None else None
    if spec is not None:
        lines = [f"  {name:<20} {getattr(spec, 'help', '')}"]
        lines += _arg_source_lines(spec)
        ctx.emit("\n".join(lines), L_INFO)
        return CommandResult.ok_result()
    local = getattr(ctx, "local_commands", None) or {}
    if name in local:
        # 本地命令的 grammar 在展示层（`cli/commands.LOCAL_SPECS`）——
        # 本模块不 import 展示层（分层），故只报 desc（不编造候选）
        ctx.emit(f"  {name:<20} {local[name]}\n"
                 "    （CLI 本地命令——参数候选由展示层声明）", L_INFO)
        return CommandResult.ok_result()
    ctx.emit(f"未知命令: {name}（/help 查看全部）", L_WARN)
    return CommandResult.user_error("unknown_command", "")


def cmd_help(ctx: CommandContext, arg: str) -> CommandResult:
    """/help —— 列出全部命令（命令注册表单源——CLI/`--exec`/服务面同源）。

    R4 修复（2026-09-25）：此前 /help 是 CLI 展示层本地命令——不在注册表，
    服务面/`--exec` 永远「未知命令」（错误文案却指向 /help——自相矛盾）。
    现由本 handler 单源渲染：注册表命令 + （CLI 注入的）本地命令段。

    子菜单补齐（2026-10-17）：`/help <命令名>` = **单命令详情**（该命令 help 行 +
    参数候选清单，见 `_help_one`）；未知命令 ⇒ 可见提示。**无参路径逐字未变**
    （全量 + 本地段 + 提示行）——加参不改既有行为。
    """
    target = (arg or "").strip()
    if target:
        return _help_one(ctx, target.split()[0])
    lines = ["命令："]
    # 0.50.0 Phase 4（D26）：命令清单来自当前 scoped registry。
    reg = getattr(ctx, "tools", None) or getattr(ctx, "master_tools", None)
    if reg is not None:
        for name in sorted(reg.command_names()):
            spec = reg.find_command(name)
            lines.append(f"  {name:<20} {getattr(spec, 'help', '')}")
    local = getattr(ctx, "local_commands", None) or {}
    if local:
        lines.append("本地命令（仅 CLI）：")
        for name, desc in local.items():
            lines.append(f"  {name:<20} {desc}")
    lines.append("提示：/ 开头 = 命令（CLI：/ 后 Tab 补全；"
                 "服务面：命令候选经 /api 消费）")
    ctx.emit("\n".join(lines), L_INFO)
    return CommandResult.ok_result()


def _rebind_resume_approval(
    *, old_loop: Any, old_context: Any, context: Any, loop: Any,
    scope: Any, session_id: str, work_dir: str,
) -> Any:
    """M1.2d：resume 的新 scope/新 context 重建 approval port。

    只从新 scope 新建 service；不复制旧 loop/service。旧 service 先 close，
    旧 loop/context 的 port 置空（防止旧结果写新日志）。返回新 service。
    """
    from deeparche.product.orch.approval_pending import ScopedApprovalPending

    old_port = (getattr(old_loop, "approval", None)
                or getattr(old_context, "approval_port", None))
    sid = str(session_id or getattr(scope, "session_id", "")
              or getattr(old_port, "session_id", "") or "")
    wd = str(work_dir or getattr(old_port, "work_dir", "")
             or getattr(old_context, "work_dir", "") or os.getcwd())
    service = ScopedApprovalPending(
        session_id=sid, work_dir=wd, context=context)
    scope.own("context", context)
    scope.own("loop", loop)
    # R1（2026-12-20）：resume 重建的 Context 已在 rebuild_core 挂载可写
    # journal——登记到同一会话 scope（与子路径 owner 同名），close 时随
    # scope 收口；EventJournal.close 幂等。旧 context 的 journal 由调用方
    # 在恢复成功后单独关闭（不在这里抢关闭，避免失败路径丢事件真源）。
    journal = getattr(context, "event_journal", None)
    if journal is not None:
        scope.own("event_journal", journal, closer=lambda j: j.close())
    scope.own("approval_pending", service, closer=lambda s: s.close())
    context.approval_port = service
    setattr(context, "_approval_pending", service)
    loop.approval = service
    if old_port is not None and old_port is not service:
        try:
            old_port.close()
        except Exception as exc:  # noqa: BLE001
            warnings.warn(f"[approval] 旧 service close 失败: {exc}",
                          RuntimeWarning, stacklevel=2)
    if old_loop is not loop:
        old_loop.approval = None
    if old_context is not None and old_context is not context:
        old_context.approval_port = None
        setattr(old_context, "_approval_pending", None)
    # P6.1b：process_host 与 approval 同属新 scope；旧 host 先 close（杀旧
    # scope 进程树），再把工具视图/context 指向新 host。禁止旧 host 服务新
    # session。
    tools = getattr(loop, "tools", None)
    old_tools = getattr(old_loop, "tools", None)
    old_host = (getattr(old_tools, "process_host", None)
                or getattr(old_context, "tool_host", None))
    if tools is not None:
        from deeparche.core.tool_host import ToolHost
        new_host = ToolHost(
            cwd=wd, env=getattr(old_host, "env", None),
            max_processes=getattr(old_host, "max_processes", 4))
        if old_host is not None and old_host is not new_host:
            try:
                old_host.close()
            except Exception as exc:  # noqa: BLE001
                warnings.warn(f"[tool_host] 旧 host close 失败: {exc}",
                              RuntimeWarning, stacklevel=2)
        scope.own("tool_host", new_host, closer=lambda h: h.close())
        tools.process_host = new_host
        setattr(context, "tool_host", new_host)
        if old_context is not None and old_context is not context:
            setattr(old_context, "tool_host", None)
    return service


def rebind_loop_components(components: Any, loop: Any,
                           context: Any = None) -> None:
    """把产品 components 的 loop/context/compaction 同步到新 loop。

    0.43.1 P1-1：`AgentLoop.copy_from`/sessions resume 会创建独立 CompactionPolicy；
    产品命令面（`/compact` 等）读 `components.compaction`，必须与
    `ctx.loop.compaction` 同源。只更新既有字段，不新增第二份策略。
    """
    if components is None or loop is None:
        return
    if hasattr(components, "loop"):
        components.loop = loop
    if context is not None and hasattr(components, "context"):
        components.context = context
    if hasattr(components, "compaction"):
        components.compaction = getattr(loop, "compaction", None)


def rebind_hot_reload(ref: Any, *, loop: Any = None, components: Any = None,
                      master_tools: Any = None) -> None:
    """B4：把 hot-reload 共享容器指向 current loop/components。

    `/sessions resume`、`/new` 重建 loop 后必须调用；否则 hot source 的
    `_agent_refresh` / `_rebuild_view` 仍操作旧 loop（热重载静默落到
    不可见实例）。
    """
    if not isinstance(ref, dict):
        return
    if loop is not None:
        ref["loop"] = loop
    if components is not None:
        ref["components"] = components
    if master_tools is not None:
        ref["master_tools"] = master_tools
        # 0.50.0 Phase 3：热重载目标跟随 scoped registry（不再旁路 master）。
        if components is not None:
            mgr = getattr(components, "hot_reload_manager", None)
            if mgr is not None and hasattr(mgr, "bind_registry"):
                try:
                    mgr.bind_registry(master_tools)
                except Exception:                        # noqa: BLE001
                    pass


def rebuild_context_for_resume(loaded: dict, transcript: list, view_count: int,
                               *, loop: Any, components: Any, tools: Any,
                               background_runner: Any, subagent_mgr: Any,
                               agent_prompt_text: str, scope: Any = None,
                               session_id: str = "",
                               work_dir: str = "",
                               workspace_checkpoint: dict | None = None,
                               tools_config: dict | None = None,
                               writer_lease: Any = None,
                               owner_id: Any = None,
                               session_store: Any = None,
                               ) -> tuple[Any, Any]:
    """resume 核心恢复（2026-08-04——CLI/TUI 共用编排动作）。

    从 CLI /sessions resume 分支提炼（展示无关部分）：新 context（saved system +
    历史 turns——缓存命中保持）+ 新 loop（继承 llm/安全/压缩）+
    Skill 目录重放 + 倾向注入恢复。

    Args:
        loaded: 会话 JSON（load 结果）
        transcript: 中性转录记录（事件派生）
        view_count: 回退截断后的可见消息数
        loop: 当前 loop（max_turns 继承源）
        components: 装配结果（llm/safety/compaction/skill_manager）
        tools: 当前工具视图（新 loop 使用）
        background_runner: 后台容器（新 loop 接线）
        subagent_mgr: 子代理管理器（rebind 新 loop）
        agent_prompt_text: 当前身份提示词（0.46：已由 saved system 承载）
        scope: 新会话的 SessionScope（M1.2d；None = 不创建 approval port，
            ask fail-closed）
        session_id: 新会话 id（scope/service）
        work_dir: 新工作区（approval bus 落点）
        workspace_checkpoint: 会话 checkpoint（工作区快照刷新写回；None =
            loaded.checkpoint）
        tools_config: 当前 `[tools]` 配置（目标投影的注入文案/预算上下文；
            None = GoalStore 配置默认）
        session_store: 显式 SessionStore（恢复挂载可写 journal 的唯一来源；
            禁止由 load_window 返回的读存档反推存储）
        owner_id: 无 lease 且需获取写租约时的显式 root owner

    Returns:
        (新 context, 新 loop)
    """
    from deeparche.orch.resume import rebuild_core

    old_loop = loop
    old_context = getattr(loop, "context", None)
    _old_journal = (getattr(old_context, "event_journal", None)
                    if old_context is not None else None)
    saved_system = loaded.get("system_prompt", "")
    # 2026-08-19 阶段2（恢复原语单源）：核心 4 步（saved system + turns
    # 截断重建 + copy_from）收敛到 orch/resume.rebuild_core——本函数保留
    # 主代理专属语义（runner 接线/子代理 rebind/Skill 重放/倾向重放）
    context, loop = rebuild_core(
        loaded, transcript, view_count, loop=loop, tools=tools,
        require_spec=True, lease=writer_lease, owner_id=owner_id,
        session_store=session_store)
    if not saved_system:
        # 无 system 无法重建——保持现状（rebuild_core 已返回原 loop）
        rebind_loop_components(components, loop, loop.context)
        return loop.context, loop
    # 异步执行接线（后台任务容器保留——copy_from 已继承，此处保持显式
    # 兼容旧调用方传入的容器；同引用无害）
    loop.background_runner = background_runner
    # 子代理调度器动态读取当前上下文（components.loop 已由
    # rebind_loop_components 跟随；无 rebind 补丁）。
    # 0.46：旧会话 saved system 无身份段 → 用当前 agent 身份补写 system
    # （不再写 user persistent；新会话 saved system 已含标记）。
    if agent_prompt_text and "<!-- agent-prompt" not in saved_system:
        from deeparche.product.orch.agents import apply_identity_transition
        apply_identity_transition(
            loop, context, getattr(components, "session", None), None,
            agent_prompt_text)
    if scope is not None:
        _rebind_resume_approval(
            old_loop=old_loop, old_context=old_context,
            context=context, loop=loop, scope=scope,
            session_id=session_id, work_dir=work_dir)
    # 0.46：工作区上下文 snapshot 与当前文件比较——不一致 → 轻量提醒
    # （不重注全文；不修改 system）。
    _ws = getattr(components, "workspace_context", None)
    if _ws is not None and hasattr(_ws, "refresh"):
        _cp = (workspace_checkpoint if workspace_checkpoint is not None
               else (loaded.get("checkpoint") or {}))
        _ws.refresh(context, _cp)
    rebind_loop_components(components, loop, context)
    # resume 生命周期：新 Context 已挂可写 journal 后，关闭旧会话 journal
    # （事件已 durable；不关闭会泄漏写线程/文件句柄）。无新 journal 时
    # 不关闭旧 journal（避免把当前会话变成无事件真源状态）。
    _new_journal = getattr(context, "event_journal", None)
    if (_old_journal is not None and _new_journal is not None
            and _old_journal is not _new_journal):
        try:
            _old_journal.close()
        except Exception as exc:  # noqa: BLE001
            warnings.warn(f"[resume] 旧 journal close 失败: {exc}",
                          RuntimeWarning, stacklevel=2)
    # 恢复后的目标投影：checkpoint 里的旧 active/paused 块必须被 goal.json
    # 当前状态替换。放在**恢复原语**内 ⇒ CLI /sessions resume、--task 自动同源；
    # 服务面 resume 在 platform open 后另有同一 projection 调用。
    from deeparche.product.tools.registry import goal_pack_enabled
    _goal_tools = getattr(components, "tools", None) or tools
    _goal_tools_cfg = (tools_config
                       or getattr(components, "tools_config", None))
    _goal_enabled = goal_pack_enabled(registry=_goal_tools,
                                      tools_config=_goal_tools_cfg)
    if session_id:
        try:
            from deeparche.product.orch.goal_projection import reconcile_session
            reconcile_session(
                work_dir=work_dir or os.getcwd(), session_id=session_id,
                context=context, tools_config=_goal_tools_cfg,
                enabled=_goal_enabled,
                inject_messages=getattr(components, "inject_messages", None))
        except Exception as exc:                             # noqa: BLE001
            warnings.warn(f"[resume] goal 投影恢复失败: {exc}",
                          RuntimeWarning, stacklevel=2)
    return context, loop


def __getattr__(name: str) -> Any:
    """模块级懒再导出（2026-09-14——"产品级单入口"批次）。

    `restore_llm_settings` 已迁移至 `product/orch/restore.py`（与
    build_restore_plan/apply_agent_identity 同源）；此处保持旧导入路径
    （`actions.base.restore_llm_settings`）可用——懒加载避免 base 模块
    导入面变重（PEP 562）。
    """
    if name == "restore_llm_settings":
        from deeparche.product.orch.restore import restore_llm_settings
        return restore_llm_settings
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def current_events(ctx: CommandContext) -> tuple:
    """展示投影唯一允许的事件源：当前 `ContextManager.events`。

    - 有 compaction ⇒ 只含当前 ContextWindow（有界）；
    - 无 compaction ⇒ 显式 UNBOUNDED 状态（不是第二 loader）；
    - 禁止把完整 journal / `loaded["events"]` 交给 `DisplayProjector.project`
      （旧页/全量展示走 `history_page`/`iter_events`）。
    """
    context = getattr(ctx, "context", None)
    return tuple(getattr(context, "events", ()) or ())


def materialize_pending_session(
    ctx: CommandContext, *, name: str = "",
    messages: list[dict] | None = None,
    system_prompt: str | None = None,
    cost_data: dict | None = None,
    checkpoint: dict | None = None,
    system_spec: dict | None = None,
) -> bool:
    """产品层唯一延迟物化入口：pending 新会话 → 事件真源 + UI 索引。

    语义（2026-12-05 统一延迟会话物化）：

    - 仅 ``ctx.pending_session`` 为真时动作；非 pending 返回 False（不制造
      第二条 writer）；
    - 建立事件真源只经平台通用 `ensure_session_journal`（不复制存储逻辑）；
    - 空命令会话也要可 /sessions resume：写 epoch + `save_index`（spec 必须
      存在，否则 fail-visible）；
    - 成功后才清 pending；失败恢复 pending 并原样抛出（下一次可重试）。

    Returns:
        True = 本次完成物化；False = 非 pending（无动作）。
    """
    if not getattr(ctx, "pending_session", False):
        return False
    context = getattr(ctx, "context", None)
    sid = str(getattr(ctx, "current_session_id", "") or "")
    session_mgr = getattr(ctx, "session_mgr", None)
    session = getattr(ctx, "session", None)
    # 先验 spec，再建事件真源：缺 spec 的 pending 不得留下无索引 event-only
    # 半边会话（旧格式也不迁移/不补 spec——继续 fail-visible）。
    if system_spec is None:
        _spec = getattr(session, "system_spec", None)
        if _spec is None:
            _spec = getattr(context, "spec", None)
        if _spec is None:
            raise RuntimeError(
                "保存失败：会话缺少 SystemPromptSpec——拒绝写入不可恢复的"
                "会话索引")
    system = (system_prompt if system_prompt is not None
              else (getattr(session, "system_message", "") or
                    getattr(context, "system_message", "")))
    from deeparche.orch.session_journal import ensure_session_journal
    _owner = (require_writer_owner(ctx)
              if getattr(session_mgr, "sessions_dir", None) is not None
              else None)
    journal = ensure_session_journal(
        context, session_mgr, sid, sync=True, owner_id=_owner)
    if journal is None:
        raise RuntimeError(
            "保存失败：当前 Context 未挂载 EventJournal（事件真源）——"
            "拒绝无事件保存；请重新 /sessions resume 重建可写 journal")
    if context is not None and callable(getattr(context, "ensure_epoch", None)):
        context.ensure_epoch(system, [])
    ctx.pending_session = False
    # PLAN-000418 T1：既有首次 materialize/save 路径补写 active 配置快照
    # （provider/model/agent；thinking_effort 仅由 /thinking 显式写）。
    from deeparche.product.orch.model_state import snapshot_session_config
    snapshot_session_config(ctx)
    try:
        save_session(
            ctx, name=name, messages=messages, system_prompt=system_prompt,
            cost_data=cost_data, checkpoint=checkpoint,
            system_spec=system_spec)
    except BaseException:
        ctx.pending_session = True
        raise
    return True


def save_session(ctx: CommandContext, *, session_id: str | None = None,
                 name: str = "", messages: list[dict] | None = None,
                 system_prompt: str | None = None,
                 cost_data: dict | None = None,
                 checkpoint: dict | None = None,
                 system_spec: dict | None = None,
                 fork: dict | None = None,
                 created_at: float | None = None,
                 usage_ledger: dict | None = None) -> None:
    """统一落盘入口（actions 层单源——2026-09-10 Phase 1 收敛）。

    此前 8 处直接 ctx.session_mgr.save——部分只传 name（system_prompt/
    cost_data 被覆盖为默认空值——重命名后 resume 丢 system 的隐患）。
    本函数保证每次落盘字段一致：None = 取当前 ctx 状态；显式值 = 覆盖
    （/fork 新 id、/new 空会话、/name 改名等场景）。

    2026-12-05：pending 新会话先经 `materialize_pending_session` 建立事件
    真源与索引；非 pending 缺 journal 仍 fail-visible（不新增 writer/兜底）。
    2026-12-12：`usage_ledger` 显式值 = fork 复制/裁切后的父 ledger；
    仅在 fork 物理复制时使用，避免从新 Context 事件重建而丢失
    `step_usages`/`elapsed` 等既有记录字段（默认 None = 既有导出语义）。
    """
    if getattr(ctx, "pending_session", False):
        materialize_pending_session(
            ctx, name=name, messages=messages, system_prompt=system_prompt,
            cost_data=cost_data, checkpoint=checkpoint,
            system_spec=system_spec)
        return
    sid = session_id or ctx.current_session_id
    _checkpoint = ctx.session.checkpoint if checkpoint is None else checkpoint
    # P0-1/P1-1 2026-10-21：命令级 typed 事件（/compact、/revert）后
    # 统一从当前 Context 刷新 EventLog + UsageLedger——不再有“只写内存”的路径。
    _context = getattr(ctx, "context", None)
    _event_journal = (getattr(_context, "event_journal", None)
                      if _context is not None else None)
    _events = current_events(ctx)
    if isinstance(_checkpoint, dict):
        # P1-5/B4：分支 Context 的持久注入必须随 save **原样覆盖** checkpoint。
        # 空列表是“已全部删除”的真实状态，必须写回 []；否则 remove 后
        # `/save` 会保留旧条目，resume 又把它复活。
        _lister = getattr(_context, "list_persistent", None)
        if callable(_lister):
            _checkpoint["persistent"] = _lister()
    if isinstance(_checkpoint, dict) and _events:
        # P4 2026-10-22：事件 journal 是唯一内容真源——索引只保留 usage_ledger
        if usage_ledger is not None:
            # fork 物理复制：原样保留复制/裁切后的父 ledger（含 step_usages/
            # elapsed）；不得用新 Context 的投影重建覆盖。
            _checkpoint["usage_ledger"] = copy.deepcopy(usage_ledger)
        else:
            _exporter = getattr(_context, "export_usage", None)
            if callable(_exporter):
                _checkpoint["usage_ledger"] = _exporter()
    # 阶段 B：有事件 journal 时，默认不再把 messages 写进 manifest；
    # 显式传入 messages（/new 空会话等）保持调用方语义。
    _messages = ([] if (_event_journal is not None and messages is None)
                 else (ctx.messages_log if messages is None else messages))
    _count = len(_messages)
    _count_is_estimate = False
    if _context is not None and _events:
        # 可见**对话 turn** 计数只按当前 ContextWindow（显式 UNBOUNDED）投影；
        # 完整历史不在此物化（旧页/全量走 history_page/iter_events）。
        # A1 2026-11-30：list/show 同一口径——命令/通知不计入消息数。
        from deeparche.orch.transcript import (
            DisplayProjector, conversation_count)
        _count = conversation_count(DisplayProjector.project(current_events(ctx)))
        _count_is_estimate = bool(
            getattr(_context, "context_window", None) is not None)
    if _event_journal is not None and hasattr(ctx.session_mgr, "save_index"):
        # 阶段 C：manifest 退役；只写 UI 索引（内容在 events.jsonl）
        _spec = system_spec
        if _spec is None:
            _session_spec = getattr(ctx.session, "system_spec", None)
            if _session_spec is not None:
                _spec = _session_spec.to_dict()
            else:
                # 单 owner 兜底：Session 投影缺失时取 Context 规格（产品装配
                # 恒有 spec；fake/平台裸会话仍写 None，不伪造）。
                _ctx_spec = getattr(getattr(ctx, "context", None), "spec", None)
                if _ctx_spec is not None:
                    _spec = _ctx_spec.to_dict()
        ctx.session_mgr.save_index(
            sid, name=name,
            system_prompt=(ctx.session.system_message
                           if system_prompt is None else system_prompt),
            system_spec=_spec,
            cost_data=((ctx.cost_tracker.to_dict() if ctx.cost_tracker else {})
                       if cost_data is None else cost_data),
            checkpoint=_checkpoint,
            message_count=_count,
            count_is_estimate=_count_is_estimate,
            fork=fork,
            created_at=created_at)
        return
    # P4 复核（选项 A）：无事件能力的存储不落索引——平台不再提供 save
    # 兜底（第三方后端必须实现事件日志 + save_index）。
    # P1-6：不是“warning 后成功”——无 journal/无 save_index 明确失败，
    # 禁止命令显示成功但重启后丢失。
    if _event_journal is None:
        raise RuntimeError(
            "保存失败：当前 Context 未挂载 EventJournal（事件真源）——"
            "拒绝无事件保存；请重新 /sessions resume 重建可写 journal")
    raise RuntimeError(
        "保存失败：存储后端缺少 save_index（索引落盘入口）——"
        "第三方后端必须实现 events.jsonl + save_index（平台不提供 save 兜底）")
