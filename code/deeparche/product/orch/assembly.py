"""
会话装配服务（2026-08-04——编排服务化：统一编排层）。

目标（一个编排、多个展示）：
- 编排逻辑全部归 orch（本模块 + agents/subagent/bootstrap）——展示层（CLI/TUI）
  只做参数收集 + 事件消费 + 渲染
- CLI 与 TUI 调同一装配 API——"统一编排层"经第二消费者实践检验

职责边界（2026-09-13 配置加载语义重设计——用户批准）：
- 本模块：装配流程（子代理解析 / tools_description 认知注入 / build_agent /
  预设应用 / 子代理实例化 / 异步接线 / checkpoint 标记）——纯编排；
- **会话配置的解析与合并单点在本模块**：域默认 ← toml 四层 ← 智能体预设 ←
  显式覆盖（`resolve_effective_session`）；展示层只交显式覆盖对象；
- 展示层保留：参数收集（argparse/覆盖构造/供应商解析）、工具注册回调注入
  （orch 不依赖 builtin）、tick 审批弹窗（事件消费）、启动信息打印
- 内核零改动（core 保持纯执行引擎）

缓存安全：tools_description 认知注入在装配期一次——之后 system 字节稳定
（前缀缓存命中保持）。
"""

from __future__ import annotations

import time
import uuid
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from deeparche.orch.scope import SessionScope
from deeparche.core.request_cleanup import CleanupSettings
from deeparche.product.orch import paths
from deeparche.product.orch.agents import (
    AgentPreset,
    agent_tools_view,
    discover_presets,
    preset_to_subagent_config,
    subagent_tools_view,
    unwrap_agent_prompt,
    wrap_agent_prompt,
)
from deeparche.product.orch.approval import (default_safety_checker,
                                             subagent_approval_audit)
from deeparche.product.orch.config import (
    SessionConfig,
    SessionOverrides,
    resolve_effective_session,
)
from deeparche.product.orch.hooks_loader import load_hooks
from deeparche.product.orch.revert import snapshot_begin, snapshot_recorder
from deeparche.orch.bootstrap import AgentComponents, build_agent
from deeparche.orch.providers import resolve_headers, resolve_request_extensions
from deeparche.product.orch.template import (
    RenderContext,
    make_child_renderer_factory,
    make_headers_renderer,
    needs_render,
)
from deeparche.orch.subagent import (
    SubAgentAssemblyPayload,
    SubAgentConfig,
    SubAgentManager,
    child_tool_policy,
    parse_subagent_policy,
)


def _filter_package_callbacks(cfg: "AssemblyConfig",
                              policy: Any = None) -> None:
    """用 effective `[tools.policy]` 过滤运行期回调注册面。

    builtin file/shell/... 已由产品工具注册器按 PackageAdmissionPlan 处理；
    subagent/skills/mcp/model_info 依赖运行期 manager，由装配回调注册，这里
    只过滤被策略拒绝的工具/命令，不建立第二套注册器。
    """
    from deeparche.builtin.registry import (
        BUILTIN_PACKAGE_BY_NAME,
        BUILTIN_PACKAGES,
    )
    from deeparche.product.tools.namespace import PackageFilterRegistry
    from deeparche.product.tools.policy import PolicySpec

    spec_policy = (policy if policy is not None
                   else PolicySpec.from_tools_config(cfg.tools_cfg))
    blocked_tools: set[str] = set()
    blocked_commands: set[str] = set()
    allowed_tools: set[str] = set()
    allowed_commands: set[str] = set()
    for spec in BUILTIN_PACKAGES:
        allowed_tools.update(spec.tools)
        allowed_commands.update(spec.commands)
    for name in ("subagent", "skills", "mcp", "model_info"):
        ref = f"builtin:{name}"
        if spec_policy.admit_package(ref):
            continue
        spec = BUILTIN_PACKAGE_BY_NAME.get(name)
        if spec is None:
            continue
        blocked_tools.update(spec.tools)
        blocked_commands.update(spec.commands)
    if not blocked_tools and not blocked_commands:
        return

    def wrap(callback: Callable[..., Any] | None):
        if callback is None:
            return None

        def _wrapped(registry: Any, *args: Any, **kwargs: Any):
            return callback(
                PackageFilterRegistry(
                    registry, blocked_tools=blocked_tools,
                    blocked_commands=blocked_commands,
                    strict=True,
                    allowed_tools=allowed_tools,
                    allowed_commands=allowed_commands),
                *args, **kwargs)

        return _wrapped

    cfg.subagent_tool_register = wrap(cfg.subagent_tool_register)
    cfg.skill_tool_register = wrap(cfg.skill_tool_register)
    if not spec_policy.admit_package("builtin:mcp"):
        # 不创建 MCPManager：连动态 mcp__ 工具也不产生。
        cfg.mcp_manager_factory = None


# ============================================================
# 装配配置（展示层参数收集 → 编排层装配——解耦点）
# ============================================================

@dataclass
class AssemblyConfig:
    """装配配置——展示层收集的全部参数（CLI/TUI 共用）。

    register_tools 由展示层注入（orch 不依赖 builtin 层——工具装配回调）。
    """

    work_dir: str
    toml_config: dict
    args: Any                       # argparse 结果（thinking/image 等模型与展示参数）
    active_spec: Any                # 供应商 spec（base_url/protocol/api_key）
    start_model: str
    pricing: Any
    media_exts: frozenset
    tools_cfg: dict
    prompts_cfg: dict
    safety_cfg: dict
    register_tools: Callable        # 工具注册回调（展示层构造——builtin 注入）
    #: 启动装配的 effective `[tools.policy]`（global + start preset 已合并）。
    #: 展示层在注册工具前解析并传入；None = 本层按 tools_cfg + start_preset
    #: 解析（嵌入方仅提供显式装配参数时使用）。
    effective_policy: Any = None
    # 配置级 hook 实例（2026-08-16 A2——展示层经 hooks_loader 加载后传入；
    # 与内部 file_watcher 自动合并）
    hooks: list[Any] = field(default_factory=list)
    # 用户工具注册函数（2026-08-18——[tools] paths 通道：展示层经
    # tools_loader 加载后传入——透传到 build_agent 第 1 步装配）
    tool_registrars: list = field(default_factory=list)
    #: always-on 业务命令层（/agent /sessions resume /cost /help…；DEC-000099 D26）。
    #: 由展示层注入（装配层不 import 产品 API）；每次 scoped registry
    #: 构建都会重新注册，不参与 [tools.policy]。
    always_on_commands: Callable[[Any], None] | None = None
    #: MCP 服务器配置构造器（orch 单源；None = 延迟 import）。
    mcp_server_builder: Callable[[dict], Any] | None = None
    #: MCP 活引用容器（调用方与装配共享；{"mgr": manager|None}）。
    mcp_ref: dict | None = None
    # 采样参数（2026-08-16 A3——resolve_model_config 产物；None=不发送）
    sampling: Any = None
    # 会话管理器（2026-08-16 有状态子代理——展示层传入；None = 子代理
    # 持久化不可用（persistent=true 请求被显式拒绝））
    session_mgr: Any = None
    # 动态当前主会话 id getter（/sessions resume、/new、fork 切换后
    # 子代理管理名单 created_by/默认上下文无需 rebind 补丁；None = 静态装配值）
    session_id_getter: Callable[[], str] | None = None
    #: 2026-12-05（统一延迟会话物化）：装配返回前是否绑定新会话 journal。
    #: 默认 False——启动 /new /cd 的新会话都只是内存 pending；
    #: 首次对话由 run_turn 通用 ensure、首次非生命周期命令由产品命令分发层
    #: materialize。resume 路径由恢复原语自行 attach 目标会话 journal。
    bind_new_session_journal: bool = False
    #: 活根运行实例 root owner（会话写租约归属；None/空 = 装配自建一枚）。
    writer_owner: str = ""
    # 凭证（展示层 resolve_api_key 解析传入——密钥不跨层；有默认值组）
    api_key: str = ""
    # 供应商注册表（2026-08-19 P3'——模型选择能力：双段 "provider/model"
    # 跨供应商解析/凭证校验 + model_info 目录数据源；展示层 load_providers
    # 解析传入；None/空 = 跨供应商不可用）
    providers: dict = field(default_factory=dict)
    # 成本预设注册表（2026-08-19 语义收敛——子代理独立记账：目标模型定价
    # 解析用——展示层 load_cost_presets 传入）
    cost_presets: dict | None = None
    # 模型级配置（展示层 resolve_model_config 解析后传入——配置解析暂留展示层，
    # 本批迁移主装配；后续可再收敛）
    thinking_efforts: tuple = ("high", "medium", "low")
    max_output_tokens: int | None = None
    context_window: int = 0
    capabilities: dict | None = None
    # tools_description 基座（展示层组装：[prompts] 配置 or 内置常量）
    tools_description_base: str = ""
    # 后台任务等待语义（2026-08-05——"wait_all" | "detach"；
    # wait_all = 主回合完成前等待后台任务（现状）；detach = 主回合结束即返回、
    # 后台继续（"主等待、子继续"——REPL/事件循环轮询收集结果与审批））
    wait_policy: str = "wait_all"
    # subagent 工具注册回调（2026-08-05——展示层注入：orch 零依赖 builtin）。
    # 签名 (registry, subagent_mgr) -> None；None = 不注册 subagent 工具
    # （配置了 [agents] 但未注入时，模型无法调用子代理——使用方必须注入）
    subagent_tool_register: Callable[[Any, Any], None] | None = None
    # 子实例**产品工具面装配**回调（2026-10-13 F3——展示层注入：orch 零依赖
    # builtin；与 subagent_tool_register 同族同模式）。
    # 签名 `assembler(registry, *, session_id, context) -> None`：把产品那套工具面
    # 注册进**新**注册表，实例绑定取值（会话 id / 上下文）指向**该子实例**。
    # None = 子实例工具面走平台 clone（共享父闭包——行为与注入前一致）。
    subagent_child_tools: Callable[..., None] | None = None
    # skill 工具注册回调（2026-08-24——展示层注入——同 subagent_tool_register
    # 模式——build_agent 内 SkillManager 创建+discover 后调用——技能工具族
    # list/search/get/count 经回调注册——无注入）
    skill_tool_register: Callable[[Any, Any], None] | None = None
    # skill 管理器实例（2026-08-24 方案 C——展示层创建 builtin.skills——
    # 参数注入——orch 零依赖 builtin）
    skill_manager: Any | None = None
    # MCP 管理器工厂回调（2026-08-24——展示层创建 builtin.mcp——参数注入）
    mcp_manager_factory: Callable[[Any], Any] | None = None
    #: hot reload 运行期句柄容器（调用方与装配共享同一 catalog/components；
    #: 未提供 = 装配自建私有容器。源集由装配按配置单点构造——不接受外部源表）。
    hot_reload_ref: dict | None = None
    # 用户工具 spec 的额外发现目录（2026-10-13 批 B：源集构造**下沉本模块**后
    # 由装配转交源工厂——此前只有 CLI 传源集 ⇒ 服务面**没有热重载**）
    extra_dirs: list[str] = field(default_factory=list)
    # 智能体预设（展示层发现与校验后传入——错误提示是展示职责）
    presets: dict[str, AgentPreset] = field(default_factory=dict)
    #: Agent Catalog（唯一发现快照；生产入口必须传入；None = 测试/嵌入
    #: 方仅给 presets 时用显式快照包装，refresh 仍走目录发现）。
    agent_catalog: Any = None
    default_preset: AgentPreset | None = None
    start_preset_name: str = "code"
    start_preset: AgentPreset | None = None
    # 提示词基座（2026-09-14 单源化）：None/空 = 未指定——由本模块统一解析
    # （CLI 与服务面/第三方同源；此前解析链在 cli/main 与 actions/agent 各
    # 一份，服务面缺整块基座——"多前端接线漂移"复发点，见审计 §5）
    agent_prompt_text: str = ""
    framework_prompt: str = ""      # build_framework_prompt（identity 注入 system）
    #: 0.46：system 固定 section（identity 永远在 system；workspace context
    #: 由 product 渲染后经 ContextManager user 通道注入——不在 system）。
    identity_text: str = ""
    #: 0.45.8：[prompts.system].order（参与渲染的 section 顺序；None=默认全量）
    system_order: tuple[str, ...] | None = None
    #: D-P1：两段 system 文本（`[prompts]`——配了就接管）
    shell_notes: str = ""
    recommended_tools: str = ""
    #: D2（2026-10-16）：用户通道**注入文案表**（`[prompts].inject_messages`）
    #: ——键集单源 `core.inject_texts.INJECT_MESSAGE_KEYS`；空 = 平台内置默认。
    inject_messages: dict = field(default_factory=dict)
    # 会话级显式覆盖（2026-09-13 配置加载语义重设计——用户批准）：
    # 优先级 显式 > 智能体预设 > toml 四层 > 域默认；合并单点在本模块
    overrides: SessionOverrides | None = None
    # H1 2026-09-25（统一模板占位符）：渲染上下文（展示层构造——session/
    # provider/model 用运行时取值函数接入）；供应商 headers 含占位符时
    # 装配点接入请求前渲染器（静态头零变化）
    render_ctx: RenderContext | None = None
    # P1 R2：子代理 live feed 注册 sink（产品 runtime 注入；orch 仅鸭子类型
    # 调用 register/unregister——不 import product；None = 子代理不注册 Host）
    subagent_live_feed_sink: Any = None


# ============================================================
# 装配结果（展示层全部运行引用——REPL/TUI 直接使用）
# ============================================================

@dataclass
class AssemblyResult:
    """装配结果——编排产物全集（展示无关）。"""

    components: AgentComponents
    loop: Any
    tools: Any                     # 当前 agent scoped registry（唯一消费源）
    master_tools: Any              # 定义池/诊断（不被能力消费）
    context: Any
    session: Any
    # 有效会话配置（域默认 ← toml ← 智能体预设 ← 显式覆盖；2026-09-13）
    # 展示层读它做展示/回填（不再从 args 猜"合并值"）
    session_config: SessionConfig
    compaction: Any
    cost_tracker: Any
    current_session_id: str
    background_runner: Any
    subagent_mgr: SubAgentManager | None
    subagent_configs: dict
    subagent_policy: dict
    #: 唯一的 Agent Catalog 对象（mapping 面；含 refresh/resolve）。
    agent_presets: Any
    default_preset: AgentPreset
    start_preset: AgentPreset
    agent_prompt_text: str
    tools_description: str
    #: 与 `agent_presets` 同一对象（显式字段用于运行期 wiring/诊断）。
    agent_catalog: Any = None
    #: hot-reload 运行期句柄（loop/components/master/catalog）；/sessions resume /new
    #: 必须把 loop/components 重绑到该共享容器，不能留旧 loop 句柄。
    hot_reload_ref: dict | None = None
    #: 0.45.8：未合并的全局 [prompts] 基线（/agent 切换的 order/底值）
    global_prompts: dict = field(default_factory=dict)
    # 会话工作区基准（P2 2026-09-16——命令层路径基准单源；CLI 上 ≡ cwd）
    work_dir: str = ""
    # 通道 C 服务（S3 2026-09-24——装配期单例：摘要器与展示面（title）
    # 共享同一实例——成本行同源，见 assemble_session 步骤 2.6）
    model_calls: Any = None
    #: M1.1：会话级所有权边界（model_calls/manager/成本亲和/后台任务）
    scope: Any = None
    #: D2（2026-10-16）：`[prompts].inject_messages` **生效表**（与
    #: `AssemblyConfig.inject_messages` 同名——**面侧读取的唯一单源**）。
    #: 为什么必须暴露：装配期解析一次（已并启动智能体的智能体级覆盖）；
    #: 面侧（CLI / 服务面 / 工具包）统一
    #: `getattr(components/assembly, "inject_messages", None)` 取值后**透传**
    #: 给消费点——**面侧不得自己读 toml**（toml 是原始全局节，装配用的是
    #: 并层结果 ⇒ 自读 = 第二条读取路径 + 口径不一致）。
    inject_messages: dict = field(default_factory=dict)
    #: 活根运行实例 root owner（会话写租约归属；scope 亦登记同名资源）。
    writer_owner: str = ""


# ============================================================
# 纯计算函数（无副作用——单元可测）
# ============================================================

def resolve_subagent_system(toml_config: dict, presets: dict[str, AgentPreset],
                            ) -> tuple[dict[str, SubAgentConfig], dict]:
    """子代理类型解析（纯计算；0.50.0 唯一来源 = 预设目录）。

    - 来源：预设 `mode="all"`（内置 code 亦为 product/agents 预设）；
    - 内联 `[agents.<name>]` 已删除：`[agents]` 只接受 directories/
      directories_mode，出现内联节即 fail-visible；
    - 不合成 code 兜底（内置缺失时菜单/类型表自然不含 code）。

    Returns:
        (subagent_configs, subagent_policy)
    """
    from deeparche.product.orch.agent_config import validate_agents_section
    if isinstance(toml_config, dict) and "agents" in toml_config:
        validate_agents_section(toml_config.get("agents"))
    configs: dict[str, SubAgentConfig] = {}
    for pname, preset_obj in presets.items():
        sub_cfg = preset_to_subagent_config(preset_obj)
        if sub_cfg is not None and pname not in configs:
            configs[pname] = sub_cfg
    policy = parse_subagent_policy(
        toml_config.get("subagent", {}) if isinstance(toml_config, dict) else None)
    return configs, policy


def build_tools_description(base: str, subagent_configs: dict[str, SubAgentConfig],
                            allow_model_change: bool = True,
                            inject_messages: dict | None = None) -> str:
    """tools_description 组装（2026-08-04 自 main.py 迁移——认知注入）。

    类型清单（含执行模式标注）+ 异步协作指引（compose:parallel 精简版）——
    system 稳定层（装配期一次，之后字节稳定 → 缓存安全）。
    2026-08-19 P3'：allow_model_change 开启时追加模型选择指引（模型可
    感知查询通道——主动查询非被动接受）；关闭时不加（零噪声——schema
    参数已含边界说明）。

    D2（2026-10-16）：两段追加文案经 `[prompts].inject_messages` 可覆盖
    ——键 `subagent_guide`（含 `{types}` 占位）/ `subagent_model_guide`。
    此前硬编码在本函数（模型可见却不可配）。**未覆盖时逐字节不变**；
    覆盖会改变 tools 描述字节（属"配置即生效"的预期后果——装配期一次）。

    Args:
        base: 基础 tools_description（[prompts] 配置或内置常量）
        subagent_configs: 子代理类型表
        allow_model_change: 模型选择开关（[subagent] 解析产物——装配期锁定）
        inject_messages: `[prompts].inject_messages` 生效表（None = 全用内置默认）
    """
    from deeparche.core.inject_texts import inject_text

    if not subagent_configs:
        return base
    type_desc = []
    for _name, _cfg in sorted(subagent_configs.items()):
        mode = getattr(_cfg, "execution_mode", "auto")
        if mode == "async":
            type_desc.append(f"{_name}(强制后台)")
        elif mode == "sync":
            type_desc.append(f"{_name}(强制同步)")
        else:
            type_desc.append(f"{_name}(auto)")
    extra = inject_text(
        inject_messages, "subagent_guide",
        "\n\n可用子代理（subagent 工具 subagent_type 可选值）: {types}"
        "\n异步协作指引：独立任务可并行（同轮多次调 subagent）；启动后台子代理后"
        "做非重叠工作，需要结果时调 subagent_wait(subagent_id) 显式等待（像同步调用；"
        "后台任务不会自动阻塞当前回合结束，未等待不要当已完成）；",
    ).format(types=", ".join(type_desc))
    if allow_model_change:
        # 模型选择指引（2026-08-19 P3'——装配期按开关生成——缓存安全）
        extra += inject_text(
            inject_messages, "subagent_model_guide",
            "\n模型选择：给子代理指定模型/思考档位前，先调 model_info "
            "查询目录（供应商/档位/成本/能力——JSONL——一行一个模型）")
    return f"{base}{extra}"


def _merge_mcp_servers(global_servers: Any, agent_servers: Any, *,
                       mode: str = "extend") -> list[dict]:
    """合并全局 + 子代理 MCP 配置（D23：按 name；agent 覆盖 main）。

    `mode="replace"`：整表替换（只用子代理声明）；
    `mode="extend"`（默认）：全局 + 子代理，同名由子代理覆盖。
    """
    if str(mode or "extend") == "replace":
        return [dict(s) for s in (agent_servers or ())
                if isinstance(s, dict) and s.get("name")]
    merged: dict[str, dict] = {}
    order: list[str] = []
    for group in (global_servers or (), agent_servers or ()):
        for srv in group:
            if not isinstance(srv, dict) or not srv.get("name"):
                continue
            name = str(srv["name"])
            if name not in merged:
                order.append(name)
            merged[name] = srv
    return [merged[name] for name in order]


def _make_agent_instance_loader(cfg: "AssemblyConfig", _model_calls: Any):
    """构造智能体级实例装载器（W0-2 2026-10-06——子代理路径用）。

    被 `SubAgentManager` 在构建**子实例**时调用一次：
        `loader(loop, registry, sub_cfg, *, work_dir) -> teardown|None`

    装载内容（全部落在**子实例**——父 loop / 父注册表 / 父摘要器**零触碰**；
    这是"覆盖不外溢父会话"在子代理路径的落地点）：

    * `tools`：`[tools].paths`（tool.toml spec）→ `load_tool_registrars` →
      按 W0-1 契约 `register(registry, *, work_dir, tools_config=None)` 注册进**子工具视图**；
    * `skills`：`[skills].directories` → 子实例**自建** SkillManager（父
      skill_manager 零触碰）→ 技能工具族注册进子视图；
    * `mcp`：全局 `[[mcp.servers]]` + 类型级 `mcp`（按 name 合并；`replace`
      整表替换）→ 子实例**自建** MCP 管理器（父 mcp_manager 零触碰）→
      受 `builtin:mcp` effective policy 准入；失败可见；返回 teardown 断开
      子级连接。builder 不再物化 MCP（单一物化路径，避免双启）。

    相对路径基准 = `sub_cfg.base_dir`（预设目录）→ 回落 work_dir。

    Args:
        cfg: 装配配置（读取 toml_config / work_dir / 产品回调）
        model_calls: 通道 C 服务单例（摘要器共享——成本行同源）

    Returns:
        装载器闭包（orch 侧调用；返回 teardown 或 None）
    """
    work_dir = cfg.work_dir

    def loader(loop, registry, sub_cfg, *, work_dir=work_dir):
        """子实例装载（见上方契约；异常按声明逐项隔离——不静默吞掉整批）。"""
        teardowns: list = []
        base = Path(sub_cfg.base_dir) if sub_cfg.base_dir else Path(work_dir)
        from deeparche.product.tools.policy import (
            coerce_policy, effective_policy, resolve_tool_view,
        )
        _sub_policy = effective_policy(
            cfg.tools_cfg, getattr(sub_cfg, "tool_policy", None),
            agent_source=f"子代理 {sub_cfg.name!r}")
        # build_child_tools 已把 invocation + 管理族排除并入最终策略；
        # 运行期包（MCP/skills/agent tools）物化后沿用同一份策略收窄工具
        # 视图（命令不随工具级过滤——`/mcp` 等命令保持）。
        _attached = child_tool_policy(registry)
        _policy = (_sub_policy if _attached is None
                   else coerce_policy(
                       _attached,
                       source=f"子代理 {sub_cfg.name!r}.tool_policy"))
        from deeparche.product.tools.namespace import PackageRef
        _admit = _policy.admit_package
        _before = set(registry.names)

        def _resolve(p: str) -> str:
            """智能体级相对路径解析（agent.toml 为基准；绝对路径原样）。"""
            _p = Path(p)
            return str(_p if _p.is_absolute() else base / _p)

        # 1. 智能体级工具包（tool.toml spec 清单——W0-1 注册契约）
        if sub_cfg.tools:
            from deeparche.product.orch.tools_loader import load_tool_registrars
            from deeparche.product.tools.namespace import (
                make_user_registrar_group,
            )
            regs = load_tool_registrars(
                [_resolve(t) for t in sub_cfg.tools], str(base),
                policy=_policy,
                source_prefix=f"agent_tools/{sub_cfg.name}")
            make_user_registrar_group(
                regs, source_prefix=f"agent_tools/{sub_cfg.name}",
                policy=_policy)(
                    registry, work_dir=work_dir,
                    tools_config=cfg.tools_cfg)

        # 2. 智能体级技能目录（子实例独立 SkillManager——"仅此智能体可见"）
        if (sub_cfg.skills and cfg.skill_tool_register is not None
                and _admit(PackageRef.parse("builtin:skills"))):
            from deeparche.product.orch.app import make_skill_manager
            _sm = make_skill_manager(work_dir, cfg.toml_config)
            for s in sub_cfg.skills:
                _sm.add_directory(_resolve(s))
            _sm.discover()
            cfg.skill_tool_register(registry, _sm)

        # 3. 全局 + 智能体级 MCP 服务器（子实例**自己的**管理器；切出断开）
        #    builder 不物化 MCP（单一物化路径 = 本装载器，避免双启）。
        _global_mcp = list(
            (((cfg.toml_config or {}).get("mcp") or {}).get("servers")
             or ()))
        _servers = _merge_mcp_servers(
            _global_mcp, getattr(sub_cfg, "mcp", None),
            mode=getattr(sub_cfg, "mcp_mode", "extend"))
        if _servers:
            if cfg.mcp_manager_factory is None:
                warnings.warn(
                    f"[MCP] 子代理 {sub_cfg.name!r} 声明了 MCP 服务器，但"
                    f"装配未注入 mcp_manager_factory——本次不连接",
                    RuntimeWarning, stacklevel=2)
            elif _admit(PackageRef.parse("builtin:mcp")):
                from deeparche.orch.bootstrap import build_mcp_server_config
                _mgr = cfg.mcp_manager_factory(registry)
                # 批量启动**单源 + 并行**（与 `orch/bootstrap.py` 主装配
                # 同源同一函数）
                _results = _mgr.start_all(
                    _servers, build=build_mcp_server_config)
                for _name, _ok, _err in _results:
                    if not _ok:
                        # 连接失败不阻断子实例（与预设激活同容错），
                        # 但**可见**（静默失效最坏）
                        warnings.warn(
                            f"[MCP] 子代理服务器 {_name!r} 启动失败: "
                            f"{_err}", RuntimeWarning, stacklevel=2)
                # S1（2026-11-30）：MCP 管理工具注册**单一 owner = 工厂**
                # （`make_mcp_manager` 创建后立即 register_mcp_tools）。此前
                # 本处在工厂返回后再注册一次 ⇒ mcp_list/mcp_changes/
                # mcp_restart 重复覆盖告警（S0 复现）；此处不得再注册。

                def _stop_mcp(_mgr=_mgr):
                    try:
                        _mgr.stop_all()
                    except Exception:
                        pass
                teardowns.append(_stop_mcp)

        # 4. 运行期物化工具按最终策略收窄（只动新增工具；命令层保持完整）
        _added = set(registry.names) - _before
        if _added:
            _allowed = resolve_tool_view(_policy, registry.names)
            for _name in list(_added):
                if _name not in _allowed:
                    registry.unregister(_name)

        if not teardowns:
            return None

        def _teardown():
            for _t in teardowns:
                try:
                    _t()
                except Exception:
                    pass
        return _teardown

    return loader


def _make_child_approval_builder(*, provider_getter: Callable[[], str],
                                 model_getter: Callable[[], str],
                                 tool_getter: Callable[[str], Any]) -> Callable:
    """构造子代理审批 checker 的 builder（0.50.0 Phase 2 closeout）。

    子 checker 在子实例装配**之前**创建（`SubAgentManager` 决定审批包装），
    而子实例的 `SystemModelCallService` 由装配器在子实例装配时创建。这里用
    **晚绑定盒**把两者接起来：builder 产出 checker 并挂 `model_calls_ref`；
    装配器建好 child 服务后回填；首次决策时 `make_checker` 才解析——reviewer
    使用**子** `[model_calls]`，不读父/全局，也不新建第二服务。

    签名（0.50.0 Phase 4）：`builder(work_dir, policy_getter)`——
    invocation 不参与审批，不再传 granted。
    """
    def _builder(work_dir: str, policy_getter):
        from deeparche.product.orch.approval import make_child_checker
        ref: dict[str, Any] = {"service": None}
        checker = make_child_checker(
            work_dir, None, include_user=True,
            parent_policy_getter=policy_getter,
            provider_getter=provider_getter,
            model_getter=model_getter,
            tool_getter=tool_getter,
            # 零参 callable：装配器回填前不构造（禁止自建第二服务）
            model_calls_service=lambda: ref["service"],
        )
        checker.model_calls_ref = ref
        return checker
    return _builder


def _make_workspace_loader(instruction_files: list,
                           text_encodings: tuple[str, ...] = ()):
    """构造子实例工作区指令装载器（W0-3 2026-10-06——子代理路径用）。

    被 `SubAgentManager` 在构建**子实例**时调用一次：
        `loader(work_dir, template) -> (text, watched)`

    为什么需要本回调：指令文件的**发现**（cwd 锚定 `AGENTS.md` + 用户级 +
    `[agent] instructions_files`）与**渲染**格式（`Instructions from: {path}`）
    都是**产品约定**；平台 orch 不发现工作区文件、不读文件
    （`product/orch/instructions.py` 是唯一实现）。故与 `hooks_loader` /
    `agent_instance_loader` 同族：产品给数据，orch 只调用。

    为什么按"父装配已发现的文件"而不是在子实例里重新发现：子实例的
    `work_dir` 与父相同（`SubAgentDeps.work_dir`），重复发现只会引入
    "父子发现结果不一致"的第二来源。**监视路径 = 注入进子 system 的那些
    指令文件**——提醒与注入一一对应（不监视未注入的内容）。

    Args:
        instruction_files: 父装配（`assemble_session` 步骤 2.5）已发现的指令
            文件路径列表——`discover_instruction_files` 的产物
        text_encodings: 父装配从 `[tools.file].text_encodings` 解析的编码策略
            （显式注入子实例渲染——builtin 不读 TOML）

    Returns:
        装载器闭包 `loader(work_dir, template)`；`template` = 调用方（子实例）
        生效的 `[prompts].instructions_template`（含智能体级覆盖）；
        返回 `(渲染文本, 监视路径)`。
    """
    files = [Path(p) for p in (instruction_files or [])]

    def loader(work_dir, template=None):
        """渲染工作区上下文（子实例 user 通道；监视全部候选路径）。"""
        from deeparche.product.orch.instructions import (
            render_workspace_context,
        )
        return (render_workspace_context(
                    files, format_template=template,
                    text_encodings=text_encodings),
                list(files))

    return loader


# ============================================================
# 装配流程（编排主入口）
# ============================================================

def _resolve_fallback_providers(cfg: "AssemblyConfig") -> list[str]:
    """解析 [agent].fallback_providers（显式启用——默认不启用）。

    位置说明（批 A 2026-09-18）：不放 [providers] 之下——该节的键会被
    `load_providers` 逐项当作 provider 定义校验（非配置节即报错），
    故置于 [agent] 作用域（会话级连接链）。

    规则（fail-visible——不静默降级）：
    - 未配置 / 空列表 → []（默认行为与现状逐字节一致）；
    - 必须是字符串列表（非空项）；id 必须存在于 providers 注册表；
    - 不得包含主供应商（语义含混）；不得重复。
    """
    raw = (cfg.toml_config.get("agent") or {}).get("fallback_providers")
    if raw is None:
        return []
    if (not isinstance(raw, list)
            or not all(isinstance(x, str) and x.strip() for x in raw)):
        raise ValueError(
            "[agent].fallback_providers 必须是字符串列表（供应商 id）")
    ids = [x.strip() for x in raw]
    if not ids:
        return []
    if len(set(ids)) != len(ids):
        raise ValueError(f"[agent].fallback_providers 含重复 id: {ids}")
    primary = getattr(cfg.active_spec, "id", None)
    if primary and primary in ids:
        raise ValueError(
            f"[agent].fallback_providers 不得包含主供应商 {primary!r}")
    missing = [i for i in ids if i not in (cfg.providers or {})]
    if missing:
        raise ValueError(
            f"[agent].fallback_providers 引用未配置供应商: {missing}"
            f"（已配置: {sorted((cfg.providers or {})) or '无'}）")
    return ids


def _resolve_headers_renderers(cfg: "AssemblyConfig"):
    """请求头渲染器（H1 2026-09-25）：headers 含占位符时才接入。

    返回 (render, child_factory)——None = 静态路径（既有行为逐字节不变）；
    错误键路径 = `[providers] headers.<名>`（供应商 id 不并入——备用链同一
    渲染器覆盖全部成员，避免错误信息指错供应商）。
    """
    ctx = cfg.render_ctx
    headers = getattr(cfg.active_spec, "headers", None)
    extensions = getattr(cfg.active_spec, "request_extensions", None)
    if ctx is None or not (needs_render(headers) or needs_render(extensions)):
        return None, None
    # 同一个渲染器同时覆盖 headers 与 request_extensions（单源占位符求值）；
    # where 只用于错误键路径，实际键在各自解析函数中补充。
    where = "[providers] headers/request_extensions"
    return (make_headers_renderer(ctx, where=where),
            make_child_renderer_factory(ctx, where=where))


def _build_fallback_chain(cfg: "AssemblyConfig", ids: list[str]):
    """构建主 + 备 FallbackLLM（仅显式配置时调用——装配单点注入）。

    S1 2026-09-19：构造下沉平台单源 `providers.build_fallback_llm`
    （与运行期 `rebuild_llm` 链重建同一实现——无第二套推导）。
    """
    from deeparche.llm.adapter import DEFAULT_EFFORT, ThinkingConfig
    from deeparche.orch.providers import build_fallback_llm

    effort = (cfg.args.thinking_effort if cfg.args.thinking_effort is not None
              else DEFAULT_EFFORT)
    _render, _child = _resolve_headers_renderers(cfg)
    return build_fallback_llm(
        primary_spec=cfg.active_spec,
        primary_model=cfg.start_model,
        fallback_specs=[cfg.providers[pid] for pid in ids],
        thinking=ThinkingConfig(enabled=cfg.args.thinking, effort=effort),
        max_output_tokens=cfg.max_output_tokens,
        sampling=cfg.sampling,
        headers_render=_render,
        headers_render_child=_child,
    )


def _assemble_session_impl(cfg: AssemblyConfig,
                           assembler: Any = None) -> AssemblyResult:
    """完整装配（2026-08-04 自 main.py 装配区迁移——统一编排层主入口）。

    流程：子代理解析 → tools_description 认知注入 → build_agent → 变量提取 →
    预设应用（视图/行为/倾向）→ 子代理实例化 → checkpoint 标记。

    Args:
        cfg: 装配配置（展示层参数收集产物）

    Returns:
        AssemblyResult（展示层全部运行引用）
    """
    # 0. Agent Catalog（DEC-000085）：唯一发现快照。生产入口传入
    # catalog；测试/嵌入方只给显式 presets 时，用显式快照包装（refresh
    # 仍走同一目录发现），不建立第二套 catalog 逻辑。
    from deeparche.product.orch.agents import AgentCatalog
    from deeparche.product.orch.config_compose import (
        resolve_agent_directory_settings,
    )
    # 活根运行实例 root owner：root 装配（含 bind_new_session_journal）承载
    # 一枚；调用方（ProductRuntime/CLI 根上下文）显式传入则沿用同一枚。
    _root_owner = (str(getattr(cfg, "writer_owner", "") or "").strip()
                   or f"root-{uuid.uuid4().hex}")
    _agent_settings = resolve_agent_directory_settings(cfg.toml_config)
    # 未显式提供 presets 的嵌入方/示例：从**唯一真实来源**发现（项目/用户/
    # product/agents）——不合成伪 code 预设（D18）。
    if not cfg.presets:
        from deeparche.product.orch.agents import discover_presets
        cfg.presets = discover_presets(
            cfg.work_dir, list(_agent_settings.values),
            include_defaults=_agent_settings.include_defaults)
    _catalog = cfg.agent_catalog
    if _catalog is None:
        _catalog = AgentCatalog.from_presets(
            cfg.presets,
            work_dir=cfg.work_dir,
            extra_dirs=list(_agent_settings.values),
            include_defaults=_agent_settings.include_defaults,
        )
        cfg.agent_catalog = _catalog
    cfg.presets = _catalog
    # 1. 子代理类型解析（tools_description 组装需在 build_agent 前）
    subagent_configs, subagent_policy = resolve_subagent_system(
        cfg.toml_config, cfg.presets)

    # 1.5 提示词基座解析（2026-09-14 单源——CLI 与服务面/第三方同源）：
    # 工具描述基座 / 倾向文本——调用方显式传入的值优先（None/空 = 未指定）。
    # 优先级（与 cli/main 一致）：
    #   工具描述：展示层传入 > [prompts].tools_description > 内置常量
    #   身份文本：启动预设 system_prompt > [prompts].framework_prompt > 内置
    from deeparche.product.orch.agents import (
        FRAMEWORK_PROMPT,
        TOOLS_DESCRIPTION,
        resolve_agent_prompts,
        system_order_from_prompts,
    )
    if cfg.start_preset is None:
        _candidate = cfg.default_preset or (cfg.presets or {}).get("code")
        if _candidate is None:
            # 0.50.0：内置 code 唯一来源 = product/agents 预设；缺失时
            # fail-visible，不再合成伪预设。
            raise ValueError(
                "未找到启动智能体预设（内置 code 缺失且未提供 default_preset"
                "——请检查 product/agents 安装完整性或显式传入预设）")
        cfg.default_preset = cfg.default_preset or _candidate
        cfg.start_preset = _candidate
        if cfg.start_preset_name in ("", "code"):
            # 空串/"code" → 默认预设名（R-1 2026-10-06：移除 "build" 旧别名）
            cfg.start_preset_name = _candidate.name
    # 启动预设 `[hooks].paths` 与全局 hooks 合并（extend=追加 / replace=覆盖）。
    _start_hooks = list(getattr(cfg.start_preset, "hooks", None) or ())
    _start_hooks_replace = (
        getattr(cfg.start_preset, "hooks_mode", "extend") == "replace"
        and getattr(cfg.start_preset, "hooks_configured", False))
    if _start_hooks or _start_hooks_replace:
        _start_loaded = load_hooks(
            _start_hooks,
            str(getattr(cfg.start_preset, "path", None) or cfg.work_dir))
        if _start_hooks_replace:
            cfg.hooks = list(_start_loaded)
        else:
            cfg.hooks = [*(cfg.hooks or ()), *_start_loaded]
    # 0.5 工具策略：global + 启动智能体 -> 单一 effective policy（DEC-000096）。
    # 展示层已在注册工具前解析并传入；嵌入方未传时在此解析（同一 resolver）。
    from deeparche.product.tools.policy import (
        PolicySpec,
        merge_policies,
    )
    _global_policy = PolicySpec.from_tools_config(cfg.tools_cfg)
    _effective_policy = (
        cfg.effective_policy if cfg.effective_policy is not None else
        merge_policies(
            _global_policy, getattr(cfg.start_preset, "tool_policy", None),
            agent_source=f"智能体预设 {cfg.start_preset.name!r}"))
    # 运行期回调注册面的包级拒绝（subagent/skills/mcp/model_info）。
    # builtin 常规包已在产品工具注册器内 by PackageAdmissionPlan 处理。
    # 0.50.0 Phase 3：定义池按**全局策略**构建；per-agent 准入在 scoped
    # registry 构建时应用（不把启动预设策略固化进定义池）。
    _filter_package_callbacks(cfg, _global_policy)
    # W0-2（2026-10-06）：`[prompts]` 智能体级覆盖（全键）——启动智能体在
    # agent.toml `[prompts]` 里声明的键按 key 覆盖全局节（作用域＝**该智能体
    # 自身的调用**：本会话装配的提示词/行为面即"自身"）。返回**新 dict**
    # ⇒ 全局 toml 配置与其它智能体零改写（不外溢）；因覆盖发生在 step 1.5、
    # 早于下方全部 `prompts_cfg.get(...)` 读取点（framework_prompt/
    # tools_description/env_block/loop_messages/reminder_templates/
    # instructions_template/memory_note_template/
    # subagent_system_template/title_prompt），故全键**一次合并即全覆盖**。
    # 注：`start_preset.system_prompt`（system.md）优先级仍高于
    # framework_prompt（见下方 agent_prompt_text 链——既有一致）。
    # 0.45.8：保存**未被智能体覆盖的全局 [prompts]**（/agent 切换的唯一底；
    # 不能用下方合并后的 cfg.prompts_cfg——那会串旧 agent 的覆盖）。
    from deeparche.product.orch.agent_config import (
        merge_agent_config,
        resolve_agent_model_calls,
        validate_prompts_table,
    )
    _base_global_prompts = validate_prompts_table(
        cfg.prompts_cfg or {}, where="[prompts]")
    # 0.50.0 Phase 2：主路径走**字段注册表合并状态机**（supplement 文档
    # 由 AgentPreset 携带）；手工构造的旧式预设（config=None）仍走替换语义
    # 的纯函数回退。
    _effective_preset_cfg = None
    if getattr(cfg.start_preset, "config", None) is not None:
        _effective_fn = getattr(cfg.start_preset, "effective_config", None)
        if callable(_effective_fn):
            _effective_preset_cfg = _effective_fn(
                cfg.toml_config or {}, cfg.work_dir)
        else:
            _effective_preset_cfg = merge_agent_config(
                cfg.toml_config or {}, cfg.start_preset.config,
                work_dir=cfg.work_dir,
                preset_dir=str(getattr(cfg.start_preset, "path", None)
                               or cfg.work_dir))
        cfg.prompts_cfg = validate_prompts_table(
            _effective_preset_cfg.get("prompts") or {}, where="[prompts]")
    else:
        cfg.prompts_cfg = resolve_agent_prompts(
            _base_global_prompts, getattr(cfg.start_preset, "prompts", None))
    # D25 修正（P1）：主代理生效 `[model_calls]`——全局 ⊕ 预设 **section 级**
    # 覆盖（未出现的 section 继承全局；空/缺省继承全局）。
    _preset_model_calls = getattr(cfg.start_preset, "model_calls", None)
    _effective_model_calls = (
        dict(_effective_preset_cfg.get("model_calls") or {})
        if _effective_preset_cfg is not None
        else dict(resolve_agent_model_calls(
            (cfg.toml_config or {}).get("model_calls"),
            _preset_model_calls) or {}))
    # 顺序约束（W0-2）：`tools_description` 读取点**必须在并层之后**——否则
    # 智能体级覆盖该键时仍取到全局值（本卡实测暴露：原先该读取点位于并层前）。
    if not cfg.tools_description_base:
        cfg.tools_description_base = (
            cfg.prompts_cfg.get("tools_description") or TOOLS_DESCRIPTION)
    if not cfg.agent_prompt_text:
        cfg.agent_prompt_text = (
            (getattr(cfg.start_preset, "system_prompt", "") or "")
            or cfg.prompts_cfg.get("framework_prompt")
            or FRAMEWORK_PROMPT)
    if not cfg.framework_prompt:
        cfg.framework_prompt = wrap_agent_prompt(cfg.agent_prompt_text)

    # D2（2026-10-16）：用户通道注入文案表——`[prompts].inject_messages`
    # （表；键集单源 `core.inject_texts.INJECT_MESSAGE_KEYS`）。非表类型
    # ⇒ 空表（消费方各自回退内置默认——不静默"半生效"）。
    # **必须在 tools_description 组装之前**解析——子代理指引段（本表
    # `subagent_guide` / `subagent_model_guide`）就嵌在 tools 描述里。
    if not cfg.inject_messages:
        _im = cfg.prompts_cfg.get("inject_messages", {}) or {}
        cfg.inject_messages = dict(_im) if isinstance(_im, dict) else {}

    # 2. tools_description 认知注入（装配期一次——缓存安全）
    tools_description = build_tools_description(
        cfg.tools_description_base, subagent_configs,
        allow_model_change=subagent_policy.get("allow_model_change", True),
        inject_messages=cfg.inject_messages)

    # 3. 组件装配（build_agent——LLM/工具/Session/上下文/压缩/循环/MCP/Skill/成本）
    # 后台任务容器：等待超时接线 [subagent] wait_timeout（2026-08-05 配置化——
    # 停滞检测超时；缺省 3600=1 小时——2026-09-13 默认开放决策）
    from deeparche.core.background import BackgroundRunner
    # 工具结果截断（0.8.0 审计 B7——[tools] 域单源；主 loop 与后台容器一致；
    # 2026-09-13：默认 20000 = DEFAULT_RESULT_TRUNCATE_CHARS——产品单点映射）
    from deeparche.product.tools.registry import build_tool_limits
    _tool_limits = build_tool_limits(cfg.tools_cfg)
    _result_truncate = _tool_limits.result_budget
    # 会话配置（2026-09-13 重设计——解析/合并单点；见模块 docstring）：
    # 本步先算"装配期有效值"（含显式覆盖、不含智能体预设）——智能体预设层
    # 在 start_preset 解析后应用（保留既有"预设后覆盖"时序）。
    session_cfg = resolve_effective_session(cfg.toml_config,
                                            overrides=cfg.overrides)
    # doom-loop 阈值（[agent] 域；0=禁用该项检测）
    _doom_warn = session_cfg.doom_loop_warn_threshold
    _doom_force = session_cfg.doom_loop_force_end_threshold
    background_runner = BackgroundRunner(
        default_timeout=subagent_policy.get("wait_timeout", 0.0),
        truncate_limit=_result_truncate,
        # D2（2026-10-16）：后台终态文案表（`background_done` /
        # `background_error`）——平台容器不读配置，值在此显式传入。
        # 未配置 ⇒ 空表 ⇒ 内置默认逐字节不变。
        inject_messages=cfg.inject_messages)
    default_async = bool((cfg.tools_cfg or {}).get("default_async", False))

    # 媒体能力统一（2026-08-06 测试暴露）：cfg.media_exts 合入 capabilities——
    # 此前依赖展示层各自构建（CLI 自建、TUI 缺失——契约不统一）
    _capabilities = dict(cfg.capabilities or {})
    if cfg.media_exts is not None:
        _capabilities["media_exts"] = cfg.media_exts

    # D-P1：两段 system 文本（配了就接管；空 = 平台内置默认）
    if not cfg.shell_notes:
        cfg.shell_notes = str(cfg.prompts_cfg.get("shell_notes", "") or "")
    if not cfg.recommended_tools:
        cfg.recommended_tools = str(
            cfg.prompts_cfg.get("recommended_tools", "") or "")

    # 2.5 工作区上下文（0.46：AGENTS/memory/global_rules——**user 通道**；
    # system 只保留身份/环境/工具指导。缓存安全：snapshot 只在会话开始注入
    # 一次；变更经 FileWatcher 轻量提醒，不触碰 system 前缀。）
    from deeparche.product.orch.config_compose import (
        resolve_instruction_settings,
    )
    from deeparche.product.orch.instructions import (
        WorkspaceContextState,
        candidate_instruction_files,
        render_memory_note,
    )
    _instr_settings = resolve_instruction_settings(cfg.toml_config)
    from deeparche.product.tools.registry import resolve_text_encodings
    # 编码策略单源 `[tools.file].text_encodings`：product 解析一次，显式注入
    # 主/子 workspace context（builtin 不读 TOML）。
    _text_encodings = resolve_text_encodings(cfg.tools_cfg)
    instruction_candidates = candidate_instruction_files(
        cfg.work_dir, extra_files=list(_instr_settings.values),
        include_anchors=_instr_settings.include_anchors)
    memory_path = paths.memory_dir(cfg.work_dir)
    memory_docs_path = paths.memory_docs_dir(cfg.work_dir)
    global_memory_path = paths.global_memory_dir()
    memory_note = render_memory_note(
        memory_path, cfg.prompts_cfg.get("memory_note_template"),
        global_memory_dir=global_memory_path)
    workspace_state = WorkspaceContextState(
        work_dir=str(cfg.work_dir),
        files=instruction_candidates,
        memory_docs_dir=memory_docs_path,
        memory_note=memory_note,
        global_rules=str(cfg.prompts_cfg.get("global_rules", "") or ""),
        instructions_template=cfg.prompts_cfg.get("instructions_template"),
        text_encodings=_text_encodings,
    )
    # 0.45.8：[prompts.system].order 单源解析（启动/切换共用）
    cfg.system_order = system_order_from_prompts(cfg.prompts_cfg)
    watched_files = workspace_state.watch_paths()

    # 显式 fallback 链（批 A 2026-09-18——默认不启用：未配置 = llm_override
    # None = build_agent 原构造路径，行为逐字节一致；配置 = 单点注入 FallbackLLM）
    _fallback_ids = _resolve_fallback_providers(cfg)
    llm_override = _build_fallback_chain(cfg, _fallback_ids) if _fallback_ids else None

    # 2.6 通道 C 服务 + 摘要器（S3 2026-09-24——系统侧模型调用单源）
    # - 摘要器注入 = SystemModelSummarizer：压缩摘要**只经** invoke("summarize")
    #   （禁止第二套 LLM 摘要请求拼装）；失败 → fail-closed（本次不压缩）；
    # - 全局 [prompts].summary_prompt 已删除（0.45.9）——出现即装配期 ValueError；
    #   智能体级摘要模板由 [model_calls] section 覆盖（effective 已合并）；
    # - 服务为装配期单例（AssemblyResult.model_calls）：摘要器与展示面
    #   （title 等）共享——成本行同源；
    # - 未配 provider 的 Spec 回退主会话供应商（title/summarize 默认开）。
    from deeparche.product.orch.model_calls import SystemModelCallService
    from deeparche.product.orch.model_calls.summarizer import SystemModelSummarizer
    # 会话对象在 build_agent 之后才回填；用晚绑定 lambda 让系统调用在
    # 实际 invoke 时拿到真实 session id（不在装配期冻结空值）。
    session = None
    components = None
    # 运行时模型状态的可变锚（**装配链审计 C**）：系统调用通道（title / summarize /
    # reviewer）的「继承当前会话」语义读它——写入点**只有**
    # `model_state.write_command_state`。必须在 SystemModelCallService 之前建立，
    # 否则 service 的 callable fallback 没有 live 源。
    _model_ref: dict = {"spec": cfg.active_spec, "model": cfg.start_model}
    model_calls = SystemModelCallService(
        cfg.work_dir,
        # 未配 provider 的 Spec → 继承当前会话供应商（**单一规则在服务层**；
        # 2026-09-30：原先由 _model_calls_provider_overrides 白名单注入，
        # 与预校验/回读各写一套 → 已统一）。用 callable 跟随 live 锚，
        # 不在装配期冻结 `cfg.active_spec` 快照。
        fallback_provider=lambda: str(
            getattr(_model_ref.get("spec"), "id", "") or ""),
        # **未配 model 的 Spec → 继承当前会话模型**（2026-10-16）：与供应商成对，
        # 否则"会话在 A 模型上、系统调用跑该供应商的 default_model"。
        fallback_model=lambda: str(_model_ref.get("model") or ""),
        session_id=lambda: getattr(session, "session_id", "") if session else "",
        # M1.1：side call 在同一会话事件时间线写 request/result（晚绑定 context）
        event_context=lambda: getattr(components, "context", None),
        # D25 修正（P1）：接收**已合并**的 effective `[model_calls]`——
        # 服务不再按 section 回读磁盘全局。
        config_override=_effective_model_calls,
    )
    summarizer = SystemModelSummarizer(cfg.work_dir, service=model_calls)
    # **会话自动命名接线**（2026-10-13 根治——用户报障"CLI 下自动命名失效"）：
    # 经平台 `BuildConfig.after_turn` 注入 ⇒ `orch/turn.run_turn` 回合收尾后调用
    # ⇒ **所有经 run_turn 的面自动具备**（CLI 交互 / --task / --exec / 服务面）。
    # 此前只有服务面显式调用，CLI 三条路径全漏 ⇒ 功能在 CLI 完全失效。
    from deeparche.product.orch.auto_title import make_after_turn
    _after_turn = make_after_turn(model_calls)
    _headers_render, _headers_render_child = _resolve_headers_renderers(cfg)
    # 工具注册表的**晚绑定盒**（2026-10-03）：安全决策需要工具声明的风险元数据
    # （只读/写本地/网络/执行代码 + 等级）——但 registry 由 build_agent 内部创建，
    # 构造 safety_checker 时还没有 ⇒ 盒先建、构建后回填，决策时经 getter 取。
    _tools_box: dict[str, Any] = {}
    components = build_agent(
        llm=llm_override,  # None = 平台自建（不变）
        work_dir=cfg.work_dir,  # 2026-08-06（测试暴露）：此前漏传——SnapshotRepo
        # 建在 cwd（大目录 baseline 28s+ 且污染 cwd）——CLI 因 cwd==work_dir
        # 巧合正常——cfg.work_dir 契约必须生效
        api_key=cfg.api_key,
        base_url=cfg.active_spec.base_url,
        model=cfg.start_model,
        protocol=cfg.active_spec.protocol,
        append_suffix=cfg.active_spec.append_suffix,
        # A′5 惰性请求头解析（使用点插值 ${ENV}——未选中供应商不参与）；
        # H1（2026-09-25）：含占位符 → 原始模板 + 请求前统一渲染
        headers=resolve_headers(cfg.active_spec, render=_headers_render) or None,
        headers_render=_headers_render,
        headers_render_child=_headers_render_child,
        request_extensions=(
            resolve_request_extensions(cfg.active_spec, render=_headers_render)
            or None
        ),
        request_extensions_render=_headers_render,
        prompt_cache=getattr(cfg.active_spec, "prompt_cache", None),
        # 连接细节映射单点（R1 尾巴 2026-09-16——[providers.<id>].timeout/
        # max_retries → BuildConfig；CLI 与服务面共用本装配函数，对齐 U1；
        # 默认 = llm.constants——不配不改行为）
        timeout=cfg.active_spec.timeout,
        max_retries=cfg.active_spec.max_retries,
        thinking=cfg.args.thinking,
        thinking_effort=cfg.args.thinking_effort,
        thinking_efforts=cfg.thinking_efforts,
        max_output_tokens=cfg.max_output_tokens,
        max_turns=session_cfg.max_turns,
        # 并行工具线程数（2026-10-16 A2⑥——[agent] max_parallel_tools 的映射
        # 单点：不在这里透传 ⇒ 键"配了但静默不生效"（无运行时症状））
        max_parallel_tools=session_cfg.max_parallel_tools,
        # 请求投影历史清理（PLAN-000073）——产品配置解析结果显式传入；
        # 漏传 ⇒ 键静默无效（core 默认关闭）。
        cleanup=CleanupSettings(
            enabled=session_cfg.cleanup_enabled,
            manual_categories=session_cfg.cleanup_manual_categories,
            auto_mode=session_cfg.cleanup_auto_mode,
            auto_categories=session_cfg.cleanup_auto_categories,
            auto_older_than_turns=session_cfg.cleanup_auto_older_than_turns,
        ),
        context_window=cfg.context_window,
        compact_soft=session_cfg.compact_soft,
        compact_hard=session_cfg.compact_hard,
        compact_force=session_cfg.compact_force,
        compact_tail=session_cfg.compact_tail,
        compact_tail_turns=session_cfg.compact_tail_turns,
        # 2026-10-16（审计提配置面）：四项新增 `[compaction]` 键的映射单点——
        # 不在这里透传 ⇒ 键"配了但静默不生效"（回退域默认，无运行时症状）
        compact_economy_min_tokens=session_cfg.compact_economy_min_tokens,
        compact_pinned_user_policy=session_cfg.compact_pinned_user_policy,
        compact_pinned_user_recent=session_cfg.compact_pinned_user_recent,
        compact_pinned_user_tokens=session_cfg.compact_pinned_user_tokens,
        compact_pinned_window_frac=session_cfg.compact_pinned_window_frac,
        compact_tail_window_frac=session_cfg.compact_tail_window_frac,
        # 2026-10-19（用户裁定）：防抖上限（0 = 不限）——同"配了必须生效"纪律
        compact_max_consecutive_compactions=(
            session_cfg.compact_max_consecutive_compactions),
        # 0.44.4 CMP-2B：摘要供应商无响应/挂起 inactivity（默认 180）
        compact_no_response_timeout_s=session_cfg.compact_no_response_timeout_s,
        framework_prompt=cfg.framework_prompt,
        identity_text=cfg.identity_text or cfg.framework_prompt,
        system_order=cfg.system_order,
        shell_notes=cfg.shell_notes,
        recommended_tools=cfg.recommended_tools,
        # D2（2026-10-16）：用户通道注入文案表（`[prompts].inject_messages`）
        # ——平台不读配置，值在此显式传入（零约定）。
        inject_messages=cfg.inject_messages,
        tools_description=tools_description,
        # S3 2026-09-24：摘要器经通道 C（智能体级 initial_prompt 已由摘要器持有——
        # 不再传平台默认摘要器；平台 BuildConfig.summary_prompt 仍保留）
        summarizer=summarizer,
        # 回合后置语义（2026-10-13——会话自动命名；见上 `_after_turn` 说明）
        after_turn=_after_turn,
        loop_messages=cfg.prompts_cfg.get("loop_messages"),
        env_block=cfg.prompts_cfg.get("env_block"),
        # 工作区上下文监视（产品计算路径——平台 FileWatcher 轻量提醒）
        watched_files=watched_files,
        reminder_templates=cfg.prompts_cfg.get("reminder_templates"),
        hooks=cfg.hooks,
        tool_registrars=cfg.tool_registrars,  # 2026-08-18（[tools] paths 通道）
        tools_config=cfg.tools_cfg,  # 2026-10-29：完整 [tools] dict
        sampling=cfg.sampling,  # 2026-08-16 A3
        # 默认安全策略（产品约定：来源层 permissions.toml + 记忆守卫——
        # 平台 build_agent 零约定不发现路径；S3 2026-09-12）
        # 2026-09-14：旧 [safety] 四参数不再传入（字段已从 BuildConfig 删除
        # ——写进去无消费者的语义陷阱；统一走 safety_checker）
        # 2026-10-03（T7）：reviewer 继承源经 **live getter** 注入——`.deeparche`
        # 里配了 reviewer 模式却没写 provider 时，装配期即可继承当前会话供应商
        # （此前漏传 ⇒ 装配期 SpecError）
        # 2026-10-03（reviewer 策略）：工具风险元数据同样经 live getter 注入——
        # 模型据此判断"只读还是破坏性"，而不是凭工具名猜（实测会把只读访问也拒掉）
        safety_checker=default_safety_checker(
            cfg.work_dir,
            provider_getter=lambda: str(
                getattr(_model_ref.get("spec"), "id", "") or ""),
            model_getter=lambda: str(_model_ref.get("model") or ""),
            # 0.50.0 Phase 2 closeout：reviewer 用**同一**通道 C 服务
            # （start 预设 `[model_calls]`；`/agent` 切换经 set_config_override
            # 自动跟随——不新建第二服务/第二来源）
            model_calls_service=model_calls,
            tool_getter=lambda name: (
                _tools_box["tools"].get(name) if _tools_box.get("tools") else None)),
        register_tools=cfg.register_tools,
        # 0.50.0 Phase 3：MCP 连接随 scoped 包物化（D20a）——定义池装配
        # 不创建/连接任何 MCP 服务器；由 CapabilitySetBuilder 在 scoped
        # registry 构建时按 effective policy 决定 connect。
        mcp_servers=[],
        mcp_manager_factory=None,
        skill_tool_register=cfg.skill_tool_register,
        skill_manager=cfg.skill_manager,
        pricing=cfg.pricing,
        # 环境快照缓存目录（平台零约定——产品显式提供本地级路径）
        env_cache_dir=paths.env_cache_dir(cfg.work_dir),
        capabilities=_capabilities,
        default_async=default_async,
        background_runner=background_runner,
        wait_policy=cfg.wait_policy,
        # 工具结果截断（0.8.0 审计 B7——[tools] result_truncate_limit 单源）
        result_truncate_limit=_result_truncate,
        # doom-loop 阈值（2026-09-13——[agent] 域配置映射；0=禁用）
        doom_loop_warn_threshold=_doom_warn,
        turn_notice_every=session_cfg.turn_notice_every,
        max_turns_warn_ahead=session_cfg.max_turns_warn_ahead,
        doom_loop_force_end_threshold=_doom_force,
    )
    # 产品渲染上下文随装配产物保存——运行期切换供应商时重建渲染器用。
    components.render_ctx = cfg.render_ctx
    loop = components.loop
    tools = components.tools
    context = components.context
    session = components.session
    compaction = components.compaction
    # M1.1：内核 fallback 摘要调用复用同一会话事件上下文
    if compaction is not None:
        compaction.event_context = context
    cost_tracker = components.cost_tracker
    # 工具面状态变化走同一投影 writer；把装配期解析的注入文案表挂到
    # master 注册表，工具 `_sync_projection` 立即投影时也能用用户配置。
    try:
        components.tools.inject_messages = cfg.inject_messages
        components.tools.cost_getter = lambda: float(cost_tracker.total_cost)
    except Exception:                                      # noqa: BLE001
        pass
    current_session_id = session.session_id
    # 回合结束的 goal 生命周期（所有面同源）：平台 `run_turn` 会调用
    # `components.after_turn`；在装配层包一层，CLI/API/--task 不再各自
    # import projection（避免 CLI→orch 新增业务 import，也避免漏接）。
    # 平台 after_turn 不携带 cancelled 标志；正常/错误/取消回合都按
    # "一个已发生回合"处理，保证投影始终与 goal.json 对齐。
    _title_after_turn = getattr(components, "after_turn", None)

    def _after_turn_with_goal(*, session, messages_log, session_id,
                              session_mgr, context=None):
        try:
            from deeparche.product.orch.goal_projection import (
                complete_session_turn,
            )
            from deeparche.product.tools.registry import goal_pack_enabled
            _goal_enabled = goal_pack_enabled(
                registry=tools, tools_config=cfg.tools_cfg)
            _cost = None
            if _goal_enabled:
                try:
                    _cost = float(cost_tracker.total_cost)
                except (AttributeError, TypeError, ValueError):
                    _cost = None
            complete_session_turn(
                work_dir=cfg.work_dir, session_id=session_id,
                context=context, tools_config=cfg.tools_cfg,
                count=True, cost_total=_cost, enabled=_goal_enabled,
                inject_messages=cfg.inject_messages)
        except Exception as exc:                           # noqa: BLE001
            warnings.warn(f"[assembly] goal 回合投影失败: "
                          f"{type(exc).__name__}: {exc}", RuntimeWarning,
                          stacklevel=2)
        if _title_after_turn is not None:
            _title_after_turn(
                session=session, messages_log=messages_log,
                session_id=session_id, session_mgr=session_mgr,
                context=context)

    components.after_turn = _after_turn_with_goal
    # 0.46：workspace context 是 user 通道（不是 system）；新会话注入一次。
    components.workspace_context = workspace_state
    workspace_state.inject_initial(context, session.checkpoint)
    # M1.1：一个会话一个 scope（owner 容器；不是内核原语）
    scope = SessionScope(session_id=current_session_id)
    scope.own("writer_owner", _root_owner)
    # 缓存保活（2026-10-21 TTL-002）：默认 off；只观察主 loop，不碰系统调用。
    from deeparche.product.orch.cache_keeper import (
        CacheKeeper, resolve_cache_config)

    def _keepalive_sink(usage: Any, cost: float | None) -> None:
        """keepalive 也做 capture-time pricing（独立 owner=keepalive）。"""
        from deeparche.llm.pricing import PricingSnapshot
        ref = _model_ref or {}
        spec = ref.get("spec")
        snap = PricingSnapshot.capture(
            cost_tracker.pricing, usage, at=time.time(),
            provider=str(getattr(spec, "id", "") or ""),
            model=str(ref.get("model") or ""),
            source=("unpriced" if not cost_tracker.pricing.priced
                    else "configured"),
        )
        cost_tracker.add_keepalive(
            usage, cost=cost, pricing_snapshot=snap.to_dict())

    cache_keeper = CacheKeeper(
        loop=loop,
        pricing_getter=lambda: cost_tracker.pricing,
        config=resolve_cache_config(cfg.toml_config, cfg.active_spec.id),
        session_id=current_session_id,
        toml_config=cfg.toml_config,
        provider_id=cfg.active_spec.id,
        usage_sink=_keepalive_sink,
    )
    components.cache_keeper = cache_keeper
    loop.set_cache_observer(cache_keeper)
    # 安全决策的工具元数据来源（晚绑定盒回填——见 safety_checker 注入处）。
    # 用 **master 注册表**（此时尚未被预设过滤成视图——reviewer 判断依据是工具
    # 自身的声明，与"当前预设能不能用"无关）
    _tools_box["tools"] = components.tools

    # B4：hot-reload 句柄容器必须在 _rebuild_view 定义前存在；/sessions resume /new
    # 通过同一容器换 loop/components，不能留装配期旧 loop 引用。
    _agent_ref: dict = (cfg.hot_reload_ref
                        if cfg.hot_reload_ref is not None else {})

    # 3.4 视图重建单源（2026-09-15——热重载与 MCP lazy 激活共用）：
    # 0.50.0 Phase 3：当前状态由 CapabilitySetBuilder 重建 scoped registry
    # （master 只作定义池）；hot reload 不向 master 旁路注册。
    _scoped_ref: dict = {}
    _hot_state: dict = {"mgr": None}

    def _publish_capability_set(cap: Any) -> None:
        _ref = _agent_ref if isinstance(_agent_ref, dict) else {}
        _loop_now = _ref.get("loop") or loop
        _comps_now = _ref.get("components") or components
        _scoped_ref["current"] = cap.registry
        _scoped_ref["set"] = cap
        _loop_now.tools = cap.registry
        try:
            _comps_now.tools = cap.registry
        except Exception:                                # noqa: BLE001
            pass
        try:
            _comps_now.capability_set = cap
        except Exception:                                # noqa: BLE001
            pass
        # MCP manager 随包：拒绝时为 None；准入时跟随 scoped。
        try:
            _comps_now.mcp_manager = cap.mcp_manager
            _mcp_ref_now = getattr(_comps_now, "mcp_ref", None)
            if isinstance(_mcp_ref_now, dict):
                _mcp_ref_now["mgr"] = cap.mcp_manager
        except Exception:                                # noqa: BLE001
            pass
        _ref["capability_set"] = cap
        _ref["tools"] = cap.registry
        _ref["master_tools"] = cap.registry
        mgr = _hot_state.get("mgr")
        if mgr is not None:
            try:
                mgr.bind_registry(cap.registry)
            except Exception:                            # noqa: BLE001
                pass

    def _rebuild_view() -> None:
        """重建当前 scoped registry（hot reload 唯一入口）。"""
        builder = _scoped_ref.get("builder")
        if builder is None:
            return
        from deeparche.product.orch.agents import get_agent_state
        from deeparche.product.tools.policy import effective_policy
        _ref = _agent_ref if isinstance(_agent_ref, dict) else {}
        _comps_now = _ref.get("components") or components
        _state = get_agent_state(_comps_now)
        _preset_now = _state.preset
        if _preset_now is None and _state.scope:
            _preset_now = _catalog.resolve(_state.scope)
        if _preset_now is None:
            _preset_now = start_preset
        _policy_now = effective_policy(
            cfg.tools_cfg, getattr(_preset_now, "tool_policy", None),
            agent_source=f"智能体预设 {_preset_now.name!r}")
        base = _scoped_ref.get("current")
        _cap_now = getattr(_comps_now, "capability_set", None)
        if _cap_now is not None:
            base = getattr(_cap_now, "registry", None) or base
        cap = builder.build(
            _preset_now, _policy_now,
            base=base if base is not None else master_tools,
            load_preset_tools=False)
        _publish_capability_set(cap)

    # MCP lazy 激活：工具直接注册进当前 scoped registry（同一对象），
    # 无需重建视图；只同步 loop/components 引用。
    def _sync_scoped_refs() -> None:
        cap = _scoped_ref.get("set")
        if cap is not None:
            _publish_capability_set(cap)

    _mcp_mgr0 = getattr(components, "mcp_manager", None)
    if _mcp_mgr0 is not None and hasattr(_mcp_mgr0, "set_on_tools_changed"):
        try:
            _mcp_mgr0.set_on_tools_changed(_sync_scoped_refs)
        except Exception:
            pass

    # 3.5 检查点（产品约定：git 快照仓库——会话基线；平台零约定由产品
    # 创建并回填 components.checkpoint；S3 2026-09-12）
    # 2026-10-15：改经 `build_snapshot_repo`（**唯一构造点**——`[snapshot]`
    # 配置解析单点在其中）；`[snapshot].enabled = false` ⇒ **整条能力停用**
    # （不建仓库，components.checkpoint 保持 None ⇒ /revert、/diff 走"无快照"
    # 降级路径，与未装 git 同一条）。
    import shutil as _shutil
    if _shutil.which("git"):
        from deeparche.product.orch.checkpoint import (
            SnapshotUnavailable, build_snapshot_repo,
            resolve_snapshot_settings)
        if resolve_snapshot_settings(cfg.toml_config).enabled:
            components.checkpoint = build_snapshot_repo(
                cfg.work_dir, cfg.toml_config)
            try:
                base = components.checkpoint.baseline()
            except SnapshotUnavailable as exc:
                # 2026-11-13（OUT-000236）：on_failure="fail" ⇒ 领域化错误
                # 中止装配（main 以干净错误呈现，不打印栈）。
                components.checkpoint = None
                components.snapshot_unavailable_reason = str(exc)
                raise
            if base:
                session.checkpoint["baseline"] = base
            else:
                # skip：核心会话继续；快照不可用可见（启动警告 + 命令面）
                _reason = (components.checkpoint.last_baseline.reason
                           if components.checkpoint.last_baseline
                           else "快照基线未建立")
                components.checkpoint = None
                components.snapshot_unavailable_reason = _reason

    # 5. 热重载装配（always-on——P2b 2026-11-30；DEC-000104）
    #    配置：`[tools] hot_reload_trigger`（auto|manual）·
    #    `hot_reload_sources_mode`（extend|replace）· `hot_reload_sources`
    #    （tools|mcp）· `hot_reload_interval`。旧 `hot_reload` /
    #    `hot_reload_mode` fail-visible（0 兼容——resolve_config 单点校验）。
    #    管理器**总是创建**；工具/命令总是注册（无源时明确 no sources）。
    _tools_cfg = cfg.toml_config.get("tools", {}) if cfg.toml_config else {}
    # P2a/P2b：tools manager 聚合 user/active agent/channel 三类可变根
    # （静态内置包不在聚合面）；只登记 owner/scope 与活回调，不持有第二张
    # ToolRegistry。源只有 tools/mcp——skills 独立懒刷新，hooks 显式重装配。
    from deeparche.product.tools.registry import ToolSourceManager

    _tool_sources = ToolSourceManager()
    from deeparche.product.orch.hot_reload import HotReloadManager, resolve_config

    _hr = resolve_config(_tools_cfg)          # 校验总是执行（fail-visible）
    # MCP 活引用：调用方（CLI）共享同一容器；否则用本装配私有容器。
    # 管理器在能力集构建时才物化 ⇒ 这里只登记容器，refresh 延迟取值。
    _mcp_live_ref = (cfg.mcp_ref
                     if isinstance(cfg.mcp_ref, dict)
                     else {"mgr": getattr(components, "mcp_manager", None)})
    try:
        components.mcp_ref = _mcp_live_ref
    except Exception:                                    # noqa: BLE001
        pass
    # 启动 preset 提前解析（tools 源的 active-agent 根/回调与 manager
    # 注册基线必须一致——避免启动后一次伪变化）。
    _start_preset_now = cfg.start_preset or cfg.default_preset
    # 运行期句柄/账本先就绪：源工厂的 active-agent 签名与 refresh 依赖它们；
    # 注册基线必须是"已装配"状态（否则首个轮询会把就绪当变化）。
    _agent_ref.update({"components": components, "loop": loop,
                       "catalog": cfg.agent_catalog,
                       "master_tools": tools})
    if _start_preset_now is not None:
        from deeparche.product.orch.agents import get_agent_state

        _agent_state_now = get_agent_state(components)
        _agent_state_now.scope = _start_preset_now.name
        _agent_state_now.preset = _start_preset_now
    from deeparche.product.orch.app import _hot_reload_sources

    _sources_map = _hot_reload_sources(
        _tool_sources, _mcp_live_ref, _tools_cfg,
        cfg.work_dir, list(cfg.extra_dirs or []),
        policy=_effective_policy, agent_ref=_agent_ref,
        preset=_start_preset_now)

    # 视图重建 = 步骤 3.4 的模块级单源 `_rebuild_view`（与 MCP lazy
    # 激活共用；2026-09-15 收敛，避免两份闭包漂移）

    def _warn_refresh(name: str, exc: Exception) -> None:
        import warnings
        warnings.warn(
            f"工具源刷新失败（{name}——保留旧注册，下次变化重试）: {exc}",
            RuntimeWarning, stacklevel=2)

    _hot_mgr = HotReloadManager(
        interval=_hr["interval"], trigger=_hr["trigger"],
        allowed=_hr["sources"],
        on_refresh=_rebuild_view, on_error=_warn_refresh)
    _hot_mgr.bind_registry(_scoped_ref.get("current") or tools)
    _hot_state["mgr"] = _hot_mgr
    # 只注册**生效源集合**（extend/replace 已由 resolve_config 单点解析）；
    # replace+[] ⇒ 零注册（无源，管理器仍存在可查询）。
    for _name in _hr["sources"]:
        _src = _sources_map.get(_name)
        if _src is not None:
            _hot_mgr.register(_name, _src[0], _src[1])
    _hot_mgr.start()
    # 装配链审计 C：运行时模型状态锚——系统调用通道的继承源（见上方 `_model_ref`）。
    components.model_ref = _model_ref
    # OUT-389：step pricing capture 的 opaque 快照提供者。内核只透传；
    # 产品层在每 step 捕获当时的 cost_tracker.pricing + provider/model。
    from deeparche.llm.pricing import PricingSnapshot

    def _step_pricing(usage: Any) -> dict:
        ref = components.model_ref or {}
        spec = ref.get("spec")
        model = str(ref.get("model") or "")
        pricing = components.cost_tracker.pricing
        return PricingSnapshot.capture(
            pricing, usage, at=time.time(),
            provider=str(getattr(spec, "id", "") or ""),
            model=model,
            source=("unpriced" if not pricing.priced else "configured"),
        ).to_dict()

    components.loop._step_pricing_provider = _step_pricing
    components.hot_reload_manager = _hot_mgr
    # 把管理器挂到**注册表实例**（`hot_reload` 工具的取用槽——与
    # `_state.register_tool_state` 同惯例：pack 的注册契约无注入位，故按注册表取）。
    # always-on：工具/命令总是注册，这里总是挂真实管理器（无源也可查询）。
    from deeparche.product.tools.hot_reload_tool import attach as _hr_attach

    _hr_attach(tools, _hot_mgr)
    # 4. 预设解析（启动预设——视图/行为/身份；解析已在 1.5 单源完成）
    default_preset = cfg.default_preset
    start_preset = cfg.start_preset or default_preset
    #: 定义池（全量静态定义 + 运行时包定义；只作诊断/scoped 构建来源）
    master_tools = tools
    # P1 2026-09-16：作用域账本写 components（get_agent_state 唯一入口）
    from deeparche.product.orch.agents import get_agent_state
    _agent_state = get_agent_state(components)
    _agent_state.scope = start_preset.name
    _agent_state.preset = start_preset
    # P2a/P2b：active agent 工具根已由步骤 5 的 tools 源登记（含签名/刷新
    # 回调）；后续 /agent 切换由 CapabilitySetBuilder.build 在同一 manager 上
    # 更新 scope（旧 agent 记录移除；回调按 active-agent 语义保留）。
    components.tool_source_manager = _tool_sources
    # 工具视图在子代理 manager 建立后由 CapabilitySetBuilder 构建（见步骤 5.1）。
    # 全局 max_turns（2026-08-19 P3'——子代理配置链的"全局层"）：预设覆盖
    # 前的装配解析值（[agent]/CLI——非 start_preset 覆盖——子代理不继承
    # 主代理预设的运行值——配置链语义）
    # 有效会话配置（智能体预设层 + 显式覆盖层——优先级 显式 > 智能体预设 >
    # toml 四层 > 域默认；2026-09-13 用户批准）。子代理链"全局层"= 含
    # toml/显式、不含主代理预设（config 链语义——子代理不继承主代理预设运行值）。
    global_max_turns = session_cfg.max_turns
    session_cfg = resolve_effective_session(cfg.toml_config,
                                            overrides=cfg.overrides,
                                            preset=start_preset)
    if session_cfg.max_turns != loop.max_turns:
        loop.max_turns = session_cfg.max_turns
    # 崩溃回收（2026-09-14）：内核接口透传（[agent] recycle_max_per_turn；
    # None = 内核默认 DEFAULT_RECYCLE_MAX_PER_TURN；0 = 禁用回收）
    if session_cfg.recycle_max_per_turn is not None:
        loop.recycle_max_per_turn = int(session_cfg.recycle_max_per_turn)
        loop.recycle_enabled = loop.recycle_max_per_turn > 0

    # 5. 子代理实例化（manager 需要 loop——build 后）
    # subagent 工具注册经展示层回调注入（2026-08-05——orch 零依赖 builtin；
    # 与 register_tools 同模式：builtin 注册由展示层提供）
    subagent_mgr = None
    if assembler is not None:
        # P3 2C：子 loop 配置级参数（max_parallel_tools/recycle/通知）与
        # 主装配同源——绑定解析后的 SessionConfig，不读父 loop 运行值。
        assembler.bind_main_runtime(session_cfg)
    from deeparche.product.orch import approval_modes as _approval_modes
    _parent_mode, _parent_source = _approval_modes.session_policy(
        cfg.work_dir, include_user=True,
        provider=str(getattr(cfg.active_spec, "id", "") or ""))

    def _parent_policy_getter() -> tuple[str | None, str]:
        return _approval_modes.session_policy(
            cfg.work_dir, include_user=True,
            provider=str(getattr(cfg.active_spec, "id", "") or ""))

    if subagent_configs or not subagent_policy["enabled"]:
        # R4-2 2026-09-18：构造收口为 Deps/Policy 两对象（唯一装配点——
        # CLI/服务面共用本函数：无第二构造路径）。
        # S2：enabled=false 仍构造 manager/gate 与工具面（调用闸在
        # run_subagent）；包存在只由 [tools.policy] 决定。显式禁用时即使
        # 类型表为空也保留管理面（既有 child 仍可 list/status/cancel/session）。
        from deeparche.orch.subagent import SubAgentDeps, SubAgentPolicy

        def _child_scope_builder(child_cfg, policy, source, *,
                                 subagent_manager=None):
            """子实例 scoped registry 构建（0.50.0 Phase 3/4——统一 builder）。

            `source` = 子实例定义池（根定义池 + 子实例产品工具面重注册），
            不是父代理当前视图；包级准入/工具级收窄均按子代理 effective
            policy 在 builder 内执行。`subagent_manager` 是 P-A 的 late-bound
            provider：builtin:subagent 包按 child effective policy 注册管理族，
            工具执行时解析当前 child manager。
            """
            from deeparche.product.tools.capability_set import (
                CapabilitySetBuilder,
            )
            from deeparche.product.tools.namespace import (
                attach_package_catalog,
                package_catalog,
            )
            # `source` 是 build_child_tools 的工具面视图（clone/重注册），
            # 不带定义池的包 catalog；包级准入与“命令随包”必须沿用定义池
            # 的同一份 catalog（否则子实例会复制出被拒绝包的命令）。
            attach_package_catalog(source, package_catalog(master_tools))
            # 命令层（/tools /notices + 业务命令）随 child scoped registry
            # 构建；MCP 连接由 agent_instance_loader 单一物化（builder 不传
            # mcp_factory/mcp_servers——避免双启）。
            _always_on = ([cfg.always_on_commands]
                          if cfg.always_on_commands is not None else [])
            _builder = CapabilitySetBuilder(
                source, work_dir=cfg.work_dir, tools_config=cfg.tools_cfg,
                always_on_commands=_always_on,
                skill_tool_register=cfg.skill_tool_register,
                skill_manager=cfg.skill_manager,
                subagent_tool_register=cfg.subagent_tool_register,
                subagent_manager=subagent_manager,
                source=f"子代理 {getattr(child_cfg, 'name', '')!r}")
            _cap = _builder.build(
                child_cfg, policy, base=source,
                load_preset_tools=False, exclude_agent_packages=True)
            return _cap.registry

        _child_approval_builder = _make_child_approval_builder(
            provider_getter=lambda: str(
                getattr(cfg.active_spec, "id", "") or ""),
            model_getter=lambda: str(
                getattr(cfg, "start_model", "") or ""),
            tool_getter=lambda name: master_tools.get(name),
        )

        subagent_mgr = SubAgentManager(
            SubAgentDeps(
                parent_loop=loop,
                # 动态当前上下文（resume/new//agent 切换后无需 rebind 补丁）
                parent_loop_getter=lambda: getattr(components, "loop", None) or loop,
                session_id_getter=cfg.session_id_getter,
                root_session_id_getter=cfg.session_id_getter,
                parent_registry=master_tools,
                # 0.50.0 Phase 4（I6）：子能力底 = 定义池；parent view 不参与。
                definition_pool=master_tools,
                capability_scope_builder=_child_scope_builder,
                session_mgr=cfg.session_mgr,
                parent_session_id=current_session_id,
                scope=scope,
                parent_approval_mode=_parent_mode,
                parent_approval_source=_parent_source,
                approval_work_dir=cfg.work_dir,
                approval_parent_work_dir=cfg.work_dir,
                approval_checker_builder=_child_approval_builder,
                approval_policy_getter=_parent_policy_getter,
                background_runner=background_runner,
                # 2026-08-19（深度硬闸激活）：subagent 工具注册回调传入——嵌套
                # manager 经同一回调注册自己的 subagent 工具（orch 零依赖
                # builtin——与父注册同款）
                tool_register=cfg.subagent_tool_register,
                # 完整实例配置链（2026-08-19 P3'——全局层兜底——子代理实例
                # 配置项：类型 → 全局 → 内置——不继承父运行值）：
                # [hooks] paths（配置级 spec——不含 file_watcher 内部合并）
                # hooks 加载回调（产品 hooks_loader——平台子代理零产品依赖）
                hooks_loader=load_hooks,
                # 子代理轮次快照（完整实例语义：工作区级共享快照仓库——
                # 回调注入——平台 persist/子代理零产品依赖；S3 2026-09-12）
                snapshot_recorder=snapshot_recorder(components),
                snapshot_begin=snapshot_begin(components),
                work_dir=cfg.work_dir,
                # T3-P1（2026-10-10）：子代理审批**超时**审计回调——平台层
                # `_wait_approval` 超时返回 "timeout"，被 loop 三值契约降级为
                # `deny`；若不区分，audit.log 里"父侧无人应答"与"用户拒绝"同形。
                # 平台零路径约定 ⇒ 由产品实现注入（与 hooks_loader 同族：
                # 约定由产品解析、orch 只调用）。
                approval_audit=subagent_approval_audit(cfg.work_dir),
                # 模型选择数据源（2026-08-19 P3'——双段解析/档位校验/定价）
                providers=cfg.providers,
                toml_config=cfg.toml_config,
                # 独立记账 + 单段校验（2026-08-19 语义收敛——子代理=完整实例）
                cost_presets=cfg.cost_presets,
                active_spec=cfg.active_spec,
                # W0-2（2026-10-06）：智能体级实例装载器——子实例自身的
                # skills/tools/mcp/summary_prompt（父会话/父摘要器零触碰）
                agent_instance_loader=_make_agent_instance_loader(
                    cfg, model_calls),
                # W0-3（2026-10-06）：子实例工作区指令装载器——`[prompts]`
                # 的 instructions_template / reminder_templates 在**子实例**
                # 的消费点（子 system 一次性注入 + 子级 FileWatcher 逐轮提醒；
                # 父 system / 父 framework_prompt 零触碰）
                workspace_loader=_make_workspace_loader(
                    instruction_candidates, _text_encodings),
                # F3（2026-10-13）：子实例**产品工具面**按子实例装配——把子实例身份
                # （会话 id + 上下文）交给产品注册路径，子代理的会话级工具状态归
                # 自己的会话（此前 clone 共享父闭包 ⇒ 落父会话）。
                child_tools_assembler=cfg.subagent_child_tools,
                # P3 2026-10-22：子代理装配器（orch 协议；唯一实现在本层）。
                # 缺失时子代理创建 fail-visible——禁止手工装配回退。
                assembler=assembler,
                # 根会话 id / 祖先链（P3 授权与嵌套 id 前缀）
                session_id=current_session_id,
                root_session_id=current_session_id,
                lineage=(),
                # P1 R2：子代理 live feed 注册 sink（产品注入；嵌套经
                # dataclasses.replace 原样继承同一 sink）
                live_feed_sink=cfg.subagent_live_feed_sink,
            ),
            SubAgentPolicy(
                configs=subagent_configs,
                max_concurrent=subagent_policy["max_concurrent"],
                max_total=subagent_policy["max_total"],
                # 工具参数 max_turns 上限（2026-09-10——[subagent] max_turns_max）
                max_turns_max=subagent_policy.get("max_turns_max", 0),
                # S2 创建闸：enabled=false -> 工具在、调用 denied；
                # max_depth 默认 3、0=不限（深度判据见 creation_denial）。
                enabled=subagent_policy["enabled"],
                max_depth=subagent_policy["max_depth"],
                # A1（2026-08-16）：[prompts] subagent_system_template 配置覆盖
                subagent_system_template=cfg.prompts_cfg.get(
                    "subagent_system_template"),
                # subagent_wait 缺省等待超时（2026-08-18 定稿：[subagent]
                # wait_timeout_ms——0=无限；缺省 1 小时）
                wait_timeout_ms=subagent_policy.get("wait_timeout_ms", 0),
                global_hooks=list(
                    ((cfg.toml_config or {}).get("hooks") or {}).get("paths") or []),
                global_max_turns=global_max_turns,
                background_timeout=subagent_policy.get("wait_timeout", 0.0),
                # 模型选择能力（[subagent] allow_model_change——2026-10-19 用户
                # 裁定默认 True=允许模型申请换模型/调档；候选可用
                # model_allowlist / model_denylist 收窄）
                allow_model_change=subagent_policy.get("allow_model_change", True),
                # 标题配置通道（2026-08-19 阶段1——[prompts] title_prompt——
                # 子代理标题与主代理同一配置源）
                global_title_prompt=cfg.prompts_cfg.get("title_prompt"),
                # W0-2（2026-10-06）：[prompts] 全局节（**已并启动智能体的
                # 智能体级覆盖**）——子实例类型提供 `[prompts]` 则**整表覆盖**；
                # 未提供继承本层。嵌套子代理模板/标题同样随实例下传。
                global_prompts=dict(cfg.prompts_cfg),
                # D25 修正：主代理生效 `[model_calls]`（子实例按 section 覆盖）
                global_model_calls=dict(_effective_model_calls),
                # 全局 [tools.policy]（子代理视图 = global + 类型 supplement）
                global_tool_policy=_global_policy,
                # D2（2026-10-16）：注入文案生效表（`[prompts].inject_messages`）
                # ——子代理层的审批超时/不可用说明、等待超时说明与后台占位文案
                # 都从它取；嵌套 manager 经 `_dc_replace(policy, depth=+1)`
                # **自动继承**（无需二次接线）。未配置 ⇒ None ⇒ 内置默认。
                inject_messages=cfg.inject_messages,
            ),
        )
        if cfg.subagent_tool_register is not None:
            # 定义池诊断面保留运行时包定义（scoped 构建会按 effective
            # policy 重新物化——不复制这些定义）。按包分别注册：subagent
            # 回调不得顺带把 model_info 写进 subagent 包（S2/I2）。
            from deeparche.builtin.registry import BUILTIN_PACKAGE_BY_NAME
            from deeparche.product.tools.namespace import (
                PackageFilterRegistry,
                PackageRef,
            )
            _allowed_tools: set[str] = set()
            _allowed_commands: set[str] = set()
            for _spec in BUILTIN_PACKAGE_BY_NAME.values():
                _allowed_tools.update(_spec.tools)
                _allowed_commands.update(_spec.commands)
            for _pkg in ("subagent", "model_info"):
                if not _global_policy.admit_package(
                        PackageRef.parse(f"builtin:{_pkg}")):
                    continue
                _blocked_tools: set[str] = set()
                _blocked_commands: set[str] = set()
                for _other in ("subagent", "model_info"):
                    if _other == _pkg:
                        continue
                    _spec = BUILTIN_PACKAGE_BY_NAME.get(_other)
                    if _spec is None:
                        continue
                    _blocked_tools.update(_spec.tools)
                    _blocked_commands.update(_spec.commands)
                cfg.subagent_tool_register(
                    PackageFilterRegistry(
                        master_tools,
                        blocked_tools=_blocked_tools,
                        blocked_commands=_blocked_commands,
                        strict=True,
                        allowed_tools=_allowed_tools,
                        allowed_commands=_allowed_commands),
                    subagent_mgr)

    # 定义池诊断面：运行时包 catalog（无论是否注册都可见 disabled/not_active）
    from deeparche.product.tools.namespace import (
        record_runtime_package_catalog,
    )
    record_runtime_package_catalog(
        master_tools, cfg.tools_cfg, policy=_global_policy)
    # 5.1 scoped registry（0.50.0 Phase 3——每个 agent 状态一份）：
    # 定义池 + effective policy + 运行时包契约 -> 当前消费源。
    if (start_preset.name and (
            getattr(start_preset, "skills", None)
            or getattr(start_preset, "tools", None)
            or getattr(start_preset, "mcp", None))):
        from deeparche.product.orch.agents import _load_agent_capabilities
        _load_agent_capabilities(
            loop, components, start_preset, master_tools=master_tools,
            work_dir=cfg.work_dir, tools_config=cfg.tools_cfg,
            policy=_effective_policy)
    from deeparche.product.tools.capability_set import CapabilitySetBuilder

    mcp_state: dict = {"manager": None}
    _always_on = ([cfg.always_on_commands]
                  if cfg.always_on_commands is not None else [])
    builder = CapabilitySetBuilder(
        master_tools,
        work_dir=cfg.work_dir,
        tools_config=cfg.tools_cfg,
        always_on_commands=_always_on,
        skill_tool_register=cfg.skill_tool_register,
        skill_manager=cfg.skill_manager,
        subagent_tool_register=cfg.subagent_tool_register,
        subagent_manager=subagent_mgr,
        mcp_factory=cfg.mcp_manager_factory,
        mcp_servers=list(
            (cfg.toml_config.get("mcp") or {}).get("servers") or []),
        mcp_server_builder=cfg.mcp_server_builder,
        mcp_state=mcp_state,
        source=(f"智能体预设 {start_preset.name!r}"),
        tool_source_manager=_tool_sources,
    )
    _scoped_ref["builder"] = builder
    cap = builder.build(
        start_preset, _effective_policy,
        session_id=current_session_id, context=context,
        load_preset_tools=False)
    _publish_capability_set(cap)
    loop.tools = cap.registry
    tools = cap.registry
    components.capability_builder = builder
    components.capability_set = cap
    try:
        components.definition_pool = master_tools
        components.always_on_commands = tuple(_always_on)
        components._capability_mcp_state = mcp_state
        _cap_mcp_ref = getattr(components, "mcp_ref", None)
        if not isinstance(_cap_mcp_ref, dict):
            _cap_mcp_ref = {}
            components.mcp_ref = _cap_mcp_ref
        _cap_mcp_ref["mgr"] = cap.mcp_manager
    except Exception:                                    # noqa: BLE001
        pass
    components.mcp_manager = cap.mcp_manager
    components.mcp_results = list(cap.mcp_results)
    if cap.mcp_manager is not None and hasattr(
            cap.mcp_manager, "set_on_tools_changed"):
        cap.mcp_manager.set_on_tools_changed(_sync_scoped_refs)
    if subagent_mgr is not None:
        # 子代理由**定义池 + 自身 effective policy** 构建 scoped（不继承
        # 父当前视图的过滤结果）；parent_loop 仍跟随当前 loop。
        set_parent = getattr(subagent_mgr, "set_parent_registry", None)
        if callable(set_parent):
            set_parent(master_tools)
    _hr_attach(cap.registry, _hot_mgr)

    # 6. 会话级持久化初始标记（/sessions resume 恢复 agent）
    session.checkpoint["agent"] = cfg.start_preset_name

    # **能力快照启动同步**（2026-10-13 收口到装配——单源）：
    # 对比上次快照 → 家族变更入待推送 → 写新快照。目的：**跨会话**让模型感知
    # "上个进程改了技能/MCP"（A5 快照对比）。
    # 为什么移到这里：此前只在 **CLI** 调用（`cli/main.py`）⇒ 服务面**从不**
    # 对比、**从不**写基线（服务面跑过的工作区没有可比对象）、变更**永不通知**。
    # 挂在装配末尾 ⇒ 凡经 `assemble_session` 的面（CLI 三条 + 服务面）**都具备**，
    # 且时序与 CLI 原调用点一致（装配后、首回合前）。
    try:
        from deeparche.product.orch import capabilities as _caps
        _caps.startup_sync(cfg.work_dir,
                           getattr(components, "skill_manager", None),
                           getattr(components, "mcp_manager", None))
    except Exception as exc:                                     # noqa: BLE001
        warnings.warn(f"[capabilities] 启动快照同步失败（跳过——不影响装配）: "
                      f"{type(exc).__name__}: {exc}", RuntimeWarning, stacklevel=2)

    # M1.1：把运行时可变对象登记到会话 scope（唯一 owner；装配后运行期
    # 只经 scope 取组件）。
    from deeparche.core.call_grant import CallGrantRegistry
    from deeparche.core.call_lease import CallLeaseRegistry
    _grants = CallGrantRegistry()
    tools.grant_registry = _grants
    _leases = CallLeaseRegistry()
    tools.lease_registry = _leases
    _leases.start_watchdog()
    scope.own("call_grants", _grants)
    scope.own("call_leases", _leases)
    from deeparche.core.tool_host import ToolHost
    from deeparche.product.tools.registry import tool_process_env
    _tool_host = ToolHost(cwd=cfg.work_dir, env=tool_process_env(cfg.tools_cfg))
    tools.process_host = _tool_host
    setattr(context, "tool_host", _tool_host)
    scope.own("tool_host", _tool_host, closer=lambda h: h.close())
    scope.own("context", context)
    # 2026-12-05/2026-12-20：显式要求时才在装配返回前建立事件真源
    # （bind_new_session_journal；默认 pending 由首轮/物化挂载）。
    # R1：主会话可写 journal 与子路径同一 owner 模型——登记到本会话
    # scope，ProductRuntime.close -> scope.close 关闭 writer journal
    # （EventJournal.close 幂等）。必须登记在 approval_pending 之前：
    # scope.close 按逆序执行 closers，journal 最后关闭，审批终态仍可写。
    if cfg.bind_new_session_journal:
        try:
            from deeparche.orch.session_journal import ensure_session_journal
            _journal = ensure_session_journal(
                context, cfg.session_mgr, current_session_id, sync=True,
                owner_id=_root_owner)
        except BaseException:
            # 装配失败不留下半构造资源；新 journal 已由 helper 自行关闭。
            try:
                scope.close()
            except BaseException:
                pass
            raise
        if _journal is not None:
            scope.own("event_journal", _journal,
                      closer=lambda j: j.close())
    from deeparche.product.orch.approval_pending import ScopedApprovalPending
    _approval_pending = ScopedApprovalPending(
        session_id=current_session_id, work_dir=cfg.work_dir,
        context=context, effective_mode=_parent_mode,
        approval_source=_parent_source,
        parent_session_id=current_session_id,
        scope_id=current_session_id,
        root_session_id=current_session_id,
        lineage=(),
        policy_getter=lambda: _approval_modes.policy_snapshot(
            cfg.work_dir,
            provider=str(getattr(cfg.active_spec, "id", "") or "")))
    setattr(context, "_approval_pending", _approval_pending)
    setattr(context, "approval_port", _approval_pending)
    loop.approval = _approval_pending
    scope.own("approval_pending", _approval_pending,
              closer=lambda s: s.close())
    scope.own("loop", loop)
    scope.own("tools", tools)
    scope.own("compaction", compaction)
    scope.own("cost_tracker", cost_tracker)
    scope.own("background_runner", background_runner,
              closer=lambda r: getattr(r, "shutdown", lambda: None)())
    scope.own("model_calls", model_calls)
    # /agent 切换经 components 更新 effective `[model_calls]`（apply_preset；
    # section 级覆盖后再交给服务）。
    setattr(components, "model_calls", model_calls)
    # S3 TreeScope：root scope 关闭时递归收口整棵子代理树（幂等）。
    scope.own("subagent_mgr", subagent_mgr,
              closer=lambda m: getattr(m, "close_all", lambda: 0)())
    # 2026-12-05：默认不绑定新会话 journal（新会话 pending，命令/首轮才
    # materialize）；只有显式要求（旧装配调用方/测试）才在装配返回前建立
    # 事件真源。resume 由恢复原语 attach 目标会话 journal。
    # 纯内存/无 sessions_dir 的测试 Context 由 helper 返回 None，不伪造。
    return AssemblyResult(
        components=components,
        loop=loop,
        tools=tools,
        master_tools=master_tools,
        context=context,
        session=session,
        session_config=session_cfg,
        compaction=compaction,
        cost_tracker=cost_tracker,
        current_session_id=current_session_id,
        background_runner=background_runner,
        subagent_mgr=subagent_mgr,
        subagent_configs=subagent_configs,
        subagent_policy=subagent_policy,
        agent_presets=cfg.presets,
        agent_catalog=cfg.agent_catalog,
        hot_reload_ref=_agent_ref,
        default_preset=default_preset,
        start_preset=start_preset,
        agent_prompt_text=cfg.agent_prompt_text,
        tools_description=tools_description,
        work_dir=cfg.work_dir,
        # 通道 C 服务单例（S3——摘要器持有同一引用；展示面经此读成本行）
        model_calls=model_calls,
        # D2（2026-10-16）：注入文案生效表（面侧读取单源——见字段注释）
        inject_messages=cfg.inject_messages,
        # 0.45.8：未合并的全局 [prompts] 基线（/agent 切换回退；防串味）
        global_prompts=dict(_base_global_prompts),
        scope=scope,
        writer_owner=_root_owner,
    )


# ============================================================
# SessionAssembler 协议的产品实现（阶段 1 影子接入；行为零变化）
# ============================================================

from deeparche.orch.session_assembler import (  # noqa: E402
    SessionAssembler, SessionBundle, SessionSpec)


class ProductSessionAssembler:
    """产品侧装配器：主代理 + 子代理的**唯一**实例装配实现。

    P3 2026-10-22：`build` 按 `session_kind` 显式分派——主代理走
    `_assemble_session_impl`（原有行为），子代理走 `_build_child_session`
    （机械装配：Context/Loop/Tools/Tracker/Runner/agent loader）。
    """

    def __init__(self, main_config: AssemblyConfig | None = None):
        # 主装配配置（P3 2C：子 loop 的 max_parallel_tools/recycle/通知等
        # 从主配置同源读取；None = 测试/内核调用，回落父 loop 运行值）。
        self._main_config = main_config
        #: 主装配解析出的 SessionConfig（_assemble_session_impl 回填——
        #: 子 loop 的配置级参数与主代理同源，不读父 loop 运行值）。
        self._session_config = None

    def bind_main_runtime(self, session_config: Any) -> None:
        """回填主装配运行配置（P3 2C——子 loop 配置级参数同源）。"""
        self._session_config = session_config

    def build(self, spec: SessionSpec) -> SessionBundle:
        if spec.session_kind == "main":
            if spec.assembly_config is None:
                raise ValueError("main session spec 缺少 assembly_config")
            res = _assemble_session_impl(spec.assembly_config, assembler=self)
            return SessionBundle(
                result=res, system=res.session.system_message,
                context=res.context, loop=res.loop, tools=res.tools,
                compaction=res.compaction, tracker=res.cost_tracker,
                runner=res.background_runner, session=res.session,
                extra=res, scope=res.scope, model_calls=res.model_calls)
        if spec.session_kind == "subagent":
            return self._build_child_session(spec)
        raise ValueError(f"未知 session_kind: {spec.session_kind!r}")

    def _build_child_session(self, spec: SessionSpec) -> SessionBundle:
        """子代理机械装配（P3 2A；策略/文本由 orch payload 给定）。"""
        payload = spec.payload
        if not isinstance(payload, SubAgentAssemblyPayload):
            raise TypeError(
                "subagent payload 必须是 SubAgentAssemblyPayload"
                f"（实际 {type(payload).__name__}）")
        deps = payload.deps
        # 每次子运行实例一枚 owner（orch run_subagent 显式注入；直接
        # _phase_build_child/装配调用缺省时本次构建自建一枚，不复用）。
        _writer_owner = (str(getattr(payload, "writer_owner", "") or "").strip()
                         or f"child-{uuid.uuid4().hex}")
        if not spec.session_id and deps.session_mgr is not None:
            raise ValueError(
                "subagent spec 缺少 session_id（持久化子代理必须有自己"
                "的会话 id——事件日志/索引路径唯一来源）")
        cfg = payload.cfg
        cfg_eff = payload.cfg_eff
        prompts = payload.prompts
        # M1.1：子代理独立 scope（owner 链 = 父 scope；关闭不波及父/兄弟）
        scope = SessionScope(session_id=spec.session_id,
                             parent=spec.parent_scope)
        scope.own("writer_owner", _writer_owner)

        # hooks 配置链（不继承父运行值）；加载失败显式报错
        sub_hooks = None
        if payload.hooks_enabled:
            hook_specs = (list(cfg.hooks) if cfg.hooks
                          else payload.policy.global_hooks)
            if hook_specs and deps.hooks_loader is not None:
                sub_hooks = deps.hooks_loader(hook_specs, deps.work_dir)

        # 独立后台容器（实例语义——不误伤父 runner）
        from deeparche.core.background import BackgroundRunner
        sub_runner = BackgroundRunner(
            default_timeout=payload.policy.background_timeout,
            inject_messages=payload.policy.inject_messages,
            # S3：task id 带子会话前缀——树内跨层/跨分支定向寻址无歧义。
            id_prefix=f"bg-{spec.session_id}")

        # 子 system：模板 + 倾向文本 + 工作区指令（顺序/空行与 2A 前逐字节一致）
        _tpl = payload.policy.subagent_system_template
        _tpl_ov = prompts.get("subagent_system_template")
        if _tpl_ov:
            if "{name}" in _tpl_ov and "{description}" in _tpl_ov:
                _tpl = _tpl_ov
            else:
                warnings.warn(
                    "[提示词] 智能体级 subagent_system_template 缺 "
                    "{name}/{description} 占位符——已回落全局模板",
                    RuntimeWarning, stacklevel=2)
        system = _tpl.format(name=cfg.name, description=cfg.description)
        if cfg_eff.system_prompt:
            system = f"{system}\n\n{cfg_eff.system_prompt}"
        _instr_text, _instr_watched = "", []
        if deps.workspace_loader is not None:
            _instr_text, _instr_watched = (
                deps.workspace_loader(
                    deps.work_dir,
                    prompts.get("instructions_template")) or ("", []))
        # 0.46：工作区上下文走 user 通道（不再拼进子 system）。

        from deeparche.core.context import ContextManager, SystemPromptSpec
        _restore = payload.restore
        _parent_context = getattr(deps.parent_loop, "context", None)
        _cleanup = getattr(_parent_context, "cleanup_settings", None)
        if isinstance(_restore, dict) and _restore:
            # P3 2B/Phase D：续接只从持久化窗口/UNBOUNDED 状态重建（system
            # 用持久化值——不用当前配置重渲染）。`from_events` 只属于测试
            # oracle/export，生产装配不得调用。
            _restore_system = str(_restore.get("system_prompt") or system)
            _usage = (_restore.get("checkpoint") or {}).get("usage_ledger")
            _spec = SystemPromptSpec.from_dict(_restore.get("system_spec"))
            _events = list(_restore.get("events") or [])
            _branch = _restore.get("branch")
            _window = _restore.get("context_window")
            if _branch:
                # P1-1/P1-2：durable 分支恢复（事件集已按 target 裁剪）。
                sub_ctx = ContextManager.from_branch(
                    _restore_system, _events,
                    next_seq=int(_restore.get("next_seq") or 0),
                    usage_ledger=_usage, spec=_spec, cleanup=_cleanup)
            elif _window:
                # BOUNDED：durable 窗口 + tail；缺失引用按 event_id 从归档补齐。
                sub_ctx = ContextManager.from_window(
                    _restore_system, _events, _window,
                    usage_ledger=_usage,
                    archive=_restore.get("event_archive"),
                    spec=_spec, cleanup=_cleanup)
            else:
                # UNBOUNDED：显式全量模型状态（无 compaction window）。
                sub_ctx = ContextManager.from_unbounded(
                    _restore_system, _events,
                    usage_ledger=_usage, spec=_spec, cleanup=_cleanup)
        else:
            # S1（2026-11-30）：子会话与主会话同一 system_spec 契约——新建
            # 子 Context 必须携带 spec，`_persist_child_session` 才能写非
            # None 的索引（此前 spec=None ⇒ /sessions resume 误判 0.45.7 旧格式）。
            # 子 system 是整段文本（模板 + 实例 system_prompt），按 identity
            # 单 section 承载；render() 与 system 逐字节一致。
            sub_ctx = ContextManager(
                system_message=system,
                spec=SystemPromptSpec.from_sections({"identity": system}),
                cleanup=_cleanup)
            if _instr_text:
                sub_ctx.inject(_instr_text, kind="workspace_context")
        # 读存档只服务 from_window 的缺失引用解析；新 journal 由下方
        # SessionStore.open_journal 建立 ⇒ 显式关闭读连接（不泄漏）。
        _restore_archive = (_restore.get("event_archive")
                            if isinstance(_restore, dict) else None)
        if _restore_archive is not None:
            try:
                _restore_archive.close()
            except Exception:                       # noqa: BLE001
                pass
        # P3 2B：子实例独立事件日志（<sub_sid>/events.jsonl；存储键唯一来源）
        event_journal = None
        _sessions_dir = getattr(deps.session_mgr, "sessions_dir", None)
        if _sessions_dir is not None and spec.session_id and payload.persist:
            open_journal = getattr(deps.session_mgr, "open_journal", None)
            if not callable(open_journal):
                raise RuntimeError(
                    "会话存储缺少 open_journal（SessionStore 契约）——"
                    "拒绝为子会话建立事件真源")
            # RES-089：子会话同样是 writable 会话——经同一 store acquire
            # 自己的 sid 租约（与主会话不同 sid；跨进程仍互斥）。
            lease = None
            acquire = getattr(deps.session_mgr, "acquire_writer", None)
            release_fn = getattr(deps.session_mgr, "release_writer", None)
            if callable(acquire):
                if not callable(release_fn):
                    raise RuntimeError(
                        "子会话存储缺少 release_writer（SessionStore 契约）"
                        "——拒绝建立无 owner 释放路径的写租约")
                lease = acquire(spec.session_id, _writer_owner)
            try:
                event_journal = open_journal(spec.session_id, lease=lease)
            except BaseException:
                if lease is not None:
                    release_fn(spec.session_id, _writer_owner)
                raise
            sub_ctx.attach_event_journal(event_journal)
            # S3 TreeScope：scope 关闭时兜底关闭 journal（manager close 已关；
            # EventJournal.close 幂等）。租约按同 owner 经 SessionStore 端口
            # 释放（不裸 lease.release()——owner 表同步清理）。
            scope.own("event_journal", event_journal,
                      closer=lambda j: j.close())
            if lease is not None:
                def _release_child_lease(_lease: Any) -> None:
                    release_fn(spec.session_id, _writer_owner)

                scope.own("session_lease", lease,
                          closer=_release_child_lease)
        sub_watcher = None
        if _instr_watched:
            from deeparche.orch.watcher import FileWatcher
            sub_watcher = FileWatcher(
                list(_instr_watched), sub_ctx,
                reminder_templates=prompts.get("reminder_templates"))

        # 子工具面（子代理自身 effective config → scoped；invocation 只做
        # 本次视图收窄——不存储、不跨 resume）
        sub_tools = subagent_tools_view(
            deps, cfg_eff,
            only_tools=payload.only_tools,
            exclude_tools=payload.exclude_tools,
            global_policy=getattr(payload.policy, "global_tool_policy", None),
            session_id=spec.session_id, context=sub_ctx,
            subagent_manager=payload.subagent_manager)

        # 独立成本追踪（pricing 由 orch 按实际模型解析）
        from deeparche.llm.pricing import CostTracker, PricingSnapshot
        sub_tracker = CostTracker(pricing=payload.pricing)

        def _sub_cost_sink(turn_usage, last_call, elapsed, steps=None):
            sub_tracker.add(turn_usage, elapsed=elapsed,
                            context_sample=True, last_call=last_call,
                            steps=steps)

        _max_turns = (
            payload.max_turns if payload.max_turns is not None
            else (cfg.max_turns if cfg.max_turns is not None
                  else (payload.policy.global_max_turns
                        if payload.policy.global_max_turns is not None else 0)))

        from deeparche.core.tools import (
            DEFAULT_MAX_PARALLEL_TOOLS as _MPT,
            DEFAULT_RESULT_TRUNCATE_CHARS as _TRUNC,
        )
        from deeparche.orch.bootstrap import build_loop
        # P3 2C（D7）：子 loop 配置级参数与主装配同源（SessionConfig），
        # 不再只读父 loop 运行值；未绑定（测试/内核）回落父 loop。
        _sc = self._session_config
        _mpt = (getattr(_sc, "max_parallel_tools", None)
                if _sc is not None else None)
        if _mpt is None:
            _mpt = getattr(deps.parent_loop, "max_parallel_tools", _MPT)
        _tne = (getattr(_sc, "turn_notice_every", None)
                if _sc is not None else None)
        if _tne is None:
            _tne = getattr(deps.parent_loop, "_turn_notice_every", 100)
        _mtwa = (getattr(_sc, "max_turns_warn_ahead", None)
                 if _sc is not None else None)
        if _mtwa is None:
            _mtwa = getattr(deps.parent_loop, "_max_turns_warn_ahead", 2)
        _rmpt = (getattr(_sc, "recycle_max_per_turn", None)
                 if _sc is not None else None)
        if _rmpt is None:
            _rmpt = getattr(deps.parent_loop, "recycle_max_per_turn", None)
        _recycle_on = (getattr(deps.parent_loop, "recycle_enabled", True)
                       if _rmpt is None else int(_rmpt) > 0)

        # P3 2C（D4）：压缩窗口按**实际使用的模型**解析（父 clone 保留状态
        # 隔离与配置，窗口随子模型覆盖）。
        _comp = (deps.parent_loop.compaction.clone()
                 if deps.parent_loop.compaction is not None else None)
        if _comp is not None:
            _model = (payload.parsed_model
                      or getattr(getattr(payload.llm, "adapter", None),
                                 "model", None))
            if _model:
                try:
                    from deeparche.orch.model_config import resolve_model_config
                    _target_spec = payload.parsed_spec or deps.active_spec
                    _cw = int(resolve_model_config(
                        _model, deps.toml_config, {},
                        model_map=getattr(_target_spec, "model_map", None),
                    ).get("context_window") or 0)
                    if _cw:
                        _comp.max_tokens = _cw
                except Exception:
                    pass

        # 子 scope 独立 model_calls（affinity/成本投影/事件上下文不共享父实例）。
        # 0.50.0 Phase 2 closeout：必须在 `build_loop` 之前创建并把引用回填给
        # 子 checker 的晚绑定盒——子 reviewer 才能使用**子** `[model_calls]`。
        from deeparche.product.orch.model_calls import SystemModelCallService
        child_model_calls = SystemModelCallService(
            deps.work_dir,
            fallback_provider=str(getattr(payload.effective_spec, "id", "") or ""),
            fallback_model=str(payload.parsed_model or ""),
            session_id=lambda: spec.session_id,
            event_context=lambda: sub_ctx,
            config_override=payload.cfg_eff.model_calls,
        )
        _mc_ref = getattr(payload.safety_checker, "model_calls_ref", None)
        if isinstance(_mc_ref, dict):
            _mc_ref["service"] = child_model_calls

        sub_loop = build_loop(
            llm=payload.llm,
            context=sub_ctx,
            tools=sub_tools,
            max_turns=_max_turns,
            hooks=([*(sub_hooks or []), sub_watcher] if sub_watcher
                   else sub_hooks),
            safety_checker=payload.safety_checker,
            compaction=_comp,
            capabilities=payload.capabilities,
            messages=prompts.get("loop_messages"),
            default_async=getattr(deps.parent_loop, "default_async", False),
            result_truncate_limit=getattr(
                deps.parent_loop, "result_truncate_limit", _TRUNC),
            max_parallel_tools=_mpt,
            turn_notice_every=_tne,
            max_turns_warn_ahead=_mtwa,
            doom_loop_warn_threshold=getattr(
                deps.parent_loop, "doom_loop_warn_threshold", 3),
            doom_loop_force_end_threshold=getattr(
                deps.parent_loop, "doom_loop_force_end_threshold", 10),
            recycle_enabled=_recycle_on,
            recycle_max_per_turn=_rmpt,
            background_runner=sub_runner,
            wait_policy="wait_all",
            usage_sink=_sub_cost_sink,
            inject_messages=payload.policy.inject_messages,
        )
        # OUT-389：子代理每 step 也捕获 pricing（独立账本/独立事件）。
        def _sub_step_pricing(usage: Any) -> dict:
            _spec = payload.parsed_spec or deps.active_spec
            _model = (payload.parsed_model
                      or getattr(getattr(payload.llm, "adapter", None),
                                 "model", "") or "")
            return PricingSnapshot.capture(
                sub_tracker.pricing, usage, at=time.time(),
                provider=str(getattr(_spec, "id", "") or ""),
                model=str(_model or ""),
                source=("unpriced" if not sub_tracker.pricing.priced
                        else "configured"),
            ).to_dict()
        sub_loop._step_pricing_provider = _sub_step_pricing

        # 智能体级提示/能力接线（产品回调装载进子实例）。
        # 全局 MCP 也属于子实例完整能力面：即使类型级 skills/tools/mcp 全空，
        # 只要有全局 `[[mcp.servers]]` 也必须进 loader（否则 child 全局 MCP
        # 永不连接）。
        _global_mcp = list(
            (((deps.toml_config or {}).get("mcp") or {}).get("servers")
             or ()))
        if cfg_eff.skills or cfg_eff.tools or cfg_eff.mcp or _global_mcp:
            if deps.agent_instance_loader is not None:
                _teardown = deps.agent_instance_loader(
                    sub_loop, sub_tools, cfg_eff, work_dir=deps.work_dir)
                if _teardown is not None:
                    sub_loop._agent_instance_teardown = _teardown
            else:
                warnings.warn(
                    f"子代理类型 {cfg.name!r} 声明了智能体级 "
                    f"skills/tools/mcp 或存在全局 MCP，但装配未注入 "
                    f"agent_instance_loader——这些声明在本子实例未生效"
                    f"（装配层需注入产品装载器）",
                    RuntimeWarning, stacklevel=2)

        # 子实例 effective `[model_calls]`（D25 修正）：摘要器绑定**子**服务
        # 实例，父 summarizer（clone 共享）零触碰。
        if payload.cfg_eff.model_calls is not None and _comp is not None:
            from deeparche.product.orch.model_calls.summarizer import (
                SystemModelSummarizer,
            )
            _comp.summarizer = SystemModelSummarizer(
                deps.work_dir, service=child_model_calls)
        from deeparche.core.call_grant import CallGrantRegistry
        from deeparche.core.call_lease import CallLeaseRegistry
        _sub_grants = CallGrantRegistry()
        sub_tools.grant_registry = _sub_grants
        _sub_leases = CallLeaseRegistry()
        sub_tools.lease_registry = _sub_leases
        _sub_leases.start_watchdog()
        scope.own("call_grants", _sub_grants)
        scope.own("call_leases", _sub_leases)
        from deeparche.core.tool_host import ToolHost
        from deeparche.product.tools.registry import tool_process_env
        _sub_host = ToolHost(
            cwd=deps.work_dir,
            env=tool_process_env((deps.toml_config or {}).get("tools")))
        sub_tools.process_host = _sub_host
        setattr(sub_ctx, "tool_host", _sub_host)
        scope.own("tool_host", _sub_host, closer=lambda h: h.close())
        scope.own("context", sub_ctx)
        from deeparche.product.orch import approval_modes as _approval_modes
        from deeparche.product.orch.approval_pending import ScopedApprovalPending
        _parent_wd = (getattr(deps, "approval_parent_work_dir", "")
                      or deps.work_dir)
        _child_wd = getattr(deps, "approval_work_dir", "") or deps.work_dir
        _provider = str(getattr(getattr(deps, "active_spec", None),
                                "id", "") or "")
        _sub_pending = ScopedApprovalPending(
            session_id=spec.session_id, work_dir=deps.work_dir,
            context=sub_ctx,
            effective_mode=getattr(deps, "parent_approval_mode", None) or "",
            approval_source="parent",
            parent_session_id=spec.parent_session_id or "",
            scope_id=spec.session_id or "",
            # S3：审计 root/origin/lineage（origin=子会话；lineage=root..父）。
            root_session_id=(spec.root_session_id
                             or getattr(deps, "root_session_id", "")
                             or spec.parent_session_id or ""),
            lineage=tuple(spec.lineage or ()),
            agent=getattr(cfg, "name", "") or "",
            policy_getter=lambda: _approval_modes.policy_snapshot(
                _parent_wd, _child_wd, provider=_provider))
        setattr(sub_ctx, "_approval_pending", _sub_pending)
        setattr(sub_ctx, "approval_port", _sub_pending)
        sub_loop.approval = _sub_pending
        scope.own("approval_pending", _sub_pending,
                  closer=lambda s: s.close())
        scope.own("loop", sub_loop)
        scope.own("tools", sub_tools)
        scope.own("compaction", getattr(sub_loop, "compaction", None))
        scope.own("cost_tracker", sub_tracker)
        scope.own("background_runner", sub_runner,
                  closer=lambda r: getattr(r, "shutdown", lambda: None)())
        scope.own("model_calls", child_model_calls)
        return SessionBundle(
            system=system, context=sub_ctx, loop=sub_loop, tools=sub_tools,
            compaction=getattr(sub_loop, "compaction", None),
            tracker=sub_tracker, runner=sub_runner, session=None,
            event_journal=event_journal, scope=scope, model_calls=child_model_calls)


def assemble_session(cfg: AssemblyConfig) -> AssemblyResult:
    """公开入口：主代理经 SessionAssembler 协议装配。"""
    return ProductSessionAssembler(cfg).build(
        SessionSpec(assembly_config=cfg, session_kind="main")).result
