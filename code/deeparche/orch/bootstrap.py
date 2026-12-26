"""
Agent 装配（Bootstrap）——编排层的总装工厂

本模块提供"按配置构建一个可运行的 Agent 组件集合"的能力。

设计原理：
- 组件组装是编排层的职责：Session / MCP / Skill 已属于编排层，
  本模块是这些编排能力的总装（Composition Root），供所有入口复用
  （CLI / WebUI / API / 测试脚本），避免每个入口重复组装逻辑。
- 分层约束：orch 层不依赖 builtin 层，内置工具注册通过 register_tools
  回调注入（由调用方传入，如 CLI 注册 file_tools / shell_tool）。
- 平台零约定（S3 2026-09-12）：本模块不读取任何产品目录、不发现配置——
  指令/记忆/权限/快照等产品语义由 product.orch.assembly 在调用前后组合
  （framework_prompt 注入、watched_files 显式传入、safety_checker 注入、
  checkpoint 回填）。
- 默认安全策略：提供框架级默认（拒绝危险命令），调用方可传入自定义策略覆盖。

核心组件：
- BuildConfig：构建配置（全部可调参数）
- AgentComponents：装配结果（所有组件的引用 + 启动信息）
- build_agent()：根据 BuildConfig 装配 Agent
- default_safety_checker()：框架级默认安全决策回调（最小语义——开关缺省关）

不负责：
- 参数解析（CLI argparse / toml 加载）
- 内置工具注册（通过 register_tools 回调）
- 交互循环与渲染（CLI 层）

使用示例：
    >>> components = build_agent(BuildConfig(
    ...     api_key="sk-xxx",
    ...     base_url="https://api.example.com/v1",
    ...     model="gpt-4",
    ...     register_tools=lambda reg: (register_file_tools(reg, "."), register_shell_tool(reg, ".")),
    ... ))
    >>> components.loop.run("Hello")
"""

from __future__ import annotations

import sys  # 2026-08-18（用户工具空注册 warn——stderr 可见不阻断）
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping

from deeparche.core.compaction import (
    DEFAULT_ECONOMY_MIN_TOKENS,
    DEFAULT_FORCE_RATIO,
    DEFAULT_HARD_RATIO,
    DEFAULT_MAX_CONSECUTIVE_COMPACTIONS,
    DEFAULT_PINNED_USER_POLICY,
    DEFAULT_PINNED_USER_RECENT,
    DEFAULT_PINNED_USER_TOKENS,
    DEFAULT_PINNED_WINDOW_FRAC,
    DEFAULT_NO_RESPONSE_TIMEOUT_S,
    DEFAULT_SOFT_RATIO,
    DEFAULT_TAIL_TOKENS,
    DEFAULT_TAIL_TURNS,
    DEFAULT_TAIL_WINDOW_FRAC,
    CompactionPolicy,
)
from deeparche.core.context import ContextManager
from deeparche.core.loop import AgentLoop
from deeparche.core.request_cleanup import CleanupSettings
from deeparche.core.tools import (DEFAULT_MAX_PARALLEL_TOOLS,
                                  DEFAULT_RESULT_TRUNCATE_CHARS, ToolRegistry)
from deeparche.llm.adapter import DEFAULT_EFFORT, THINKING_EFFORTS, ProtocolAdapter, ThinkingConfig
from deeparche.llm.constants import DEFAULT_MAX_RETRIES, DEFAULT_TIMEOUT_S
from deeparche.llm.client import LLMClient
from deeparche.llm.pricing import CostTracker, ModelPricing
from deeparche.orch.model_config import (DEFAULT_CONTEXT_WINDOW,
                                         model_context_limit)
from deeparche.orch.providers import resolve_env_value
from deeparche.orch.session import Session
# 2026-08-24（MCP 独立化——builtin 域）：MCPManager 经工厂回调注入（CLI
# 提供——orch 零依赖 builtin）；MCPServerConfig 纯数据类在 core（orch→core 正向）
from deeparche.core.types import MCPServerConfig


# ============================================================
# 默认安全策略（平台级默认——显式路径；产品默认见 product.orch.approval）
# ============================================================

def default_safety_checker(work_dir: str | None = None,
                           require_approval: bool | None = None,
                           *,
                           permission_paths: Any = None,
                           extra_rules: Any = None) -> Any:
    """框架级默认安全决策回调（make_checker 包装——平台零约定）。

    安全模型（用户定稿——最小语义）：
    - 审批开关缺省关（require_approval=None → 配置（若传入）[approval]
      tool_confirmation——缺省 False——直接调用内核工具都能转）
    - 开启后：未匹配 → ask（用户审批）
    - 规则：单一 [permissions].rules（DEC-000080）；未命中 → 开关 ? ask : allow
    - fs 越界：开关开 → ask（reason 标注工作区外）——开关关 → allow

    平台零约定（S3）：不发现任何配置路径——permission_paths /
    extra_rules 全部显式传入（None = 不加载）；
    产品路径（两级 permissions.toml）见 product.orch.approval。

    Args:
        work_dir: 工作目录（fs 越界判定基准）
        require_approval: 显式覆盖审批开关（None = 读配置）
        permission_paths: permissions 配置路径序列（None = 无）
        extra_rules: 附加规则（如产品的记忆守卫——None = 无）

    Returns:
        checker 回调（注入 loop.safety_checker——None 工作目录时返回 None
        ——最小语义全放行）
    """
    if work_dir is None:
        return None
    from deeparche.orch.approval import make_checker
    return make_checker(work_dir,
                        require_approval=require_approval,
                        extra_rules=list(extra_rules) if extra_rules else None,
                        permission_paths=permission_paths,
                        )


# ============================================================
# 构建配置
# ============================================================

@dataclass
class BuildConfig:
    """Agent 构建配置——全部可调参数。

    属性说明：
        work_dir: 工作目录（工具执行与 Session 环境快照的基准）
        api_key / base_url / model / protocol: LLM 连接配置
        llm: LLM 一级注入（A′3 2026-09-12——测试/自定义协议/自建服务；
            提供时跳过 adapter/client 构建；None = 按连接配置构建）
        thinking: 是否启用推理
        max_output_tokens: 每次请求的最大输出 Token 数
        max_turns: Agent 最大轮次（0 = 不限制——默认；护栏 = doom-loop）
        max_parallel_tools: 并行工具执行线程数（默认单源 =
            `core.tools.DEFAULT_MAX_PARALLEL_TOOLS`；产品 `[agent]
            max_parallel_tools` 解析后经装配层透传）
        context_window: 上下文窗口（0 = 未收录且未配置——压缩判定暂停并
            告警；0.8.0 审计 B1 删除自动估算公式）
        compact_soft / compact_hard / compact_force / compact_tail /
        compact_tail_turns: 压缩阈值与尾部保留配置（tail_turns = 自动路径
            至少逐字保留的回合数）
        compact_economy_min_tokens / compact_pinned_user_tokens /
        compact_pinned_window_frac / compact_tail_window_frac: 折叠经济性
            下限、pinned 用户消息上限、两个窗口占比上限（2026-10-16 提配置面
            ——默认值单源 = `core.compaction.DEFAULT_*`）
        compact_max_consecutive_compactions: 压缩防抖上限（2026-10-19 提配置面
            ——0 = 不限；默认值单源 = `core.compaction.
            DEFAULT_MAX_CONSECUTIVE_COMPACTIONS`）
        result_truncate_limit: 工具结果截断阈值（[tools] 域；默认取单源
            `core.tools.DEFAULT_RESULT_TRUNCATE_CHARS`
            ——单源 `core.tools.DEFAULT_RESULT_TRUNCATE_CHARS`——
            0.8.0 审计 B7 入配置域，主/子代理同源）
        framework_prompt / tools_description / global_rules: Session 系统消息组成
        safety_checker: 安全决策回调（None = 框架默认——最小语义全放行）
        register_tools: 工具注册回调（接收 ToolRegistry），
            用于注入内置工具/MCP 之外的注册逻辑（orch 不依赖 builtin）
        mcp_servers: MCP 服务器配置列表（toml [[mcp.servers]] 格式）
        pricing: 定价模型（None = MiMo 默认定价）
        watched_files: 文件变更监视路径（文件或目录——平台 FileWatcher
            轻量提醒，不修改 system；路径显式传入——产品侧计算指令文件
            与记忆目录；None = 不监视）
    """

    work_dir: str = "."
    api_key: str = ""
    base_url: str = "https://api.openai.com/v1"
    model: str = "mimo-v2.5-pro"
    protocol: str = "compatible"  # "compatible" | "responses" | "claude"
    # LLM 一级注入（A′3——测试/自定义协议；None = 按连接配置构建）
    llm: Any = None
    thinking: bool = True
    # 思考深度档位（None = 用 DEFAULT_EFFORT"high"）；直传各家 API（零映射，Codex 透传语义）
    thinking_effort: str | None = None
    # 可用档位列表（toml thinking_efforts 覆盖；/thinking 循环切换用）
    thinking_efforts: tuple[str, ...] = THINKING_EFFORTS
    # 默认最大输出 = None（Kilo 默认不传 max_tokens，服务端用模型默认值）
    max_output_tokens: int | None = None
    max_turns: int = 0  # 0 = 不限制（路线 A 2026-09-13——doom-loop 为护栏）
    #: 并行工具执行线程数（默认值单源 = `core.tools.DEFAULT_MAX_PARALLEL_TOOLS`
    #: =4——2026-10-16 A2⑥ 提配置面：产品 `[agent] max_parallel_tools` 映射到
    #: 本字段；装配层透传给 `build_loop`——不通传即"配了但静默不生效"）
    max_parallel_tools: int = DEFAULT_MAX_PARALLEL_TOOLS
    context_window: int = 0  # 0 = 未收录未配置（压缩暂停 + 告警——B1）
    # 压缩策略默认值**单源** = `core.compaction.DEFAULT_*`（2026-10-16 单源收口
    # ——此前本类/`product/orch/config.py`/解析器/RuntimeConfig 各写一遍字面量）
    compact_soft: float = DEFAULT_SOFT_RATIO
    compact_hard: float = DEFAULT_HARD_RATIO
    compact_force: float = DEFAULT_FORCE_RATIO
    compact_tail: int = DEFAULT_TAIL_TOKENS
    #: D-P1（2026-10-16）：两段 system 文本（配了就接管；空 = 内置默认）
    shell_notes: str = ""
    recommended_tools: str = ""
    #: D2（2026-10-16）：用户通道**注入文案表**（`[prompts].inject_messages`）
    #: ——键集单源 `core.inject_texts.INJECT_MESSAGE_KEYS`；空 = 内置默认。
    #: 平台**不读配置**：值由装配方解析后显式传入（零约定）。
    inject_messages: dict = field(default_factory=dict)
    #: 自动/手动压缩逐字保留最近 N 个**回合**（1 回合 = 一条 user 及其后的
    #: assistant/tool；N=0 时只保留当前在途回合 S）
    compact_tail_turns: int = DEFAULT_TAIL_TURNS
    #: 折叠经济性下限 / pinned 用户消息上限 / 两个窗口占比上限
    #: （2026-10-16 审计：此前硬编码在 CompactionPolicy 内、不可配；
    #: 默认值单源 = `core.compaction.DEFAULT_*`，此处只做透传）
    compact_economy_min_tokens: int = DEFAULT_ECONOMY_MIN_TOKENS
    #: 折叠区 user 保留策略（all/recent/none）与 recent 条数
    compact_pinned_user_policy: str = DEFAULT_PINNED_USER_POLICY
    compact_pinned_user_recent: int = DEFAULT_PINNED_USER_RECENT
    compact_pinned_user_tokens: int = DEFAULT_PINNED_USER_TOKENS
    compact_pinned_window_frac: float = DEFAULT_PINNED_WINDOW_FRAC
    compact_tail_window_frac: float = DEFAULT_TAIL_WINDOW_FRAC
    #: 压缩防抖上限（2026-10-19 用户裁定提配置面——此前硬编码 2 会闩锁成
    #: 永久停压；**0 = 不限（默认）**；默认值单源 = `core.compaction.
    #: DEFAULT_MAX_CONSECUTIVE_COMPACTIONS`）
    compact_max_consecutive_compactions: int = DEFAULT_MAX_CONSECUTIVE_COMPACTIONS
    #: 摘要供应商无响应/挂起 inactivity 秒（`[compaction]
    #: no_response_timeout_s`；默认 180；每 token/数据块重置；⚠ 0 非法）
    compact_no_response_timeout_s: float = DEFAULT_NO_RESPONSE_TIMEOUT_S
    # 工具结果截断（0.8.0 审计 B7——[tools] result_truncate_limit；主/子同源；
    # 默认单源 core.tools.DEFAULT_RESULT_TRUNCATE_CHARS；0=禁用截断）
    result_truncate_limit: int = DEFAULT_RESULT_TRUNCATE_CHARS
    # doom-loop 检测阈值（2026-09-13 开放配置——[agent] 域映射；
    # 0 = 禁用该项检测——护栏可调）
    doom_loop_warn_threshold: int = 3
    #: 无上限会话进度提示间隔（0=关闭）——A4 2026-10-16 显式化
    turn_notice_every: int = 100
    #: 接近 max_turns 的提前告警量（仅上限模式）——A4 2026-10-16 显式化
    max_turns_warn_ahead: int = 2
    doom_loop_force_end_threshold: int = 10
    framework_prompt: str = ""
    #: 0.46：system 固定 section（identity 永远在 system；workspace context
    #: 由产品渲染后经 ContextManager user 通道注入——不再进 system）。
    identity_text: str = ""
    #: 0.45.8：参与渲染的 section 顺序（可子集；None = 默认全量顺序）。
    system_order: tuple[str, ...] | None = None
    tools_description: str = ""
    # 自定义 hook 实例（2026-08-16 A2——配置级 hook 通道：展示层经
    # hooks_loader 加载后传入；与 watched_files 生成的 file_watcher 合并；
    # None = 无）
    hooks: list[Any] | None = None
    # 用户工具注册函数（2026-08-18——[tools] paths 通道：展示层经
    # tools_loader 加载后传入——回调注入合约
    # `register(registry, *, work_dir, tools_config=None) -> None`（W0-1 2026-10-06 统一）
    # ——work_dir = 装配期工作目录（= 本 BuildConfig.work_dir）；
    # build_agent 第 1 步（内置工具注册后）执行——静态装配期——缓存红线；
    # None = 无）
    tool_registrars: list[Callable[..., Any]] | None = None
    #: 用户工具注册时注入的完整 [tools] 配置（product 传入；orch 不解析 TOML）
    tools_config: dict[str, Any] | None = None
    # 采样参数（2026-08-16 A3——请求级；None = 全不发送）
    sampling: Any = None
    safety_checker: Any | None = None
    register_tools: Callable[[ToolRegistry], Any] | None = None
    mcp_servers: list[dict] | None = None
    # MCP 管理器工厂回调（2026-08-24——展示层创建 builtin.mcp.MCPManager——
    # 参数注入——orch 零依赖 builtin——签名 (registry) -> MCPManager）
    mcp_manager_factory: Callable[[ToolRegistry], Any] | None = None
    # skill 管理器实例（2026-08-24 方案 C——展示层创建 builtin.skills
    # SkillManager——参数注入——orch 零依赖 builtin；None = 无技能）
    skill_manager: Any | None = None
    # skill 工具注册回调（2026-08-24——展示层注入：orch 零依赖 builtin——
    # 同 subagent_tool_register 模式——SkillManager 创建+discover 后调用——
    # 技能工具族经回调注册（list/search/get/count——无注入））
    skill_tool_register: Callable[[ToolRegistry, Any], Any] | None = None
    # 模型媒体能力（含 modalities/video_fps/video_resolution；None = 纯文本，媒体一律占位）
    capabilities: dict | None = None
    # 2026-09-14（死配置收口）：external_path_default / safety_rules /
    # safety_tool_defaults / default_permission 四个遗留字段删除——S3 之后
    # 安全决策统一经 safety_checker 注入（产品 permissions.toml），平台不再
    # 保留无消费者的旧字段（写进去也不生效 = 语义陷阱）
    pricing: ModelPricing | None = None
    # 供应商级自定义请求头 + 路径后缀开关（2026-09-10 单源——主装配与
    # 运行时切换/子代理覆盖同源；headers 值支持 ${ENV} 插值——见 providers 解析）
    append_suffix: bool = True
    headers: dict[str, str] | None = None
    # H1 2026-09-25（统一模板占位符）：headers 请求前渲染器 + 子代理重绑工厂
    # （产品注入——平台只透传；None = 静态路径，行为不变）
    headers_render: Callable[[Mapping[str, str]], dict[str, str]] | None = None
    headers_render_child: "Callable[[str, str], Callable[[Mapping[str, str]], dict[str, str]]] | None" = None
    # 2026-10-21（affinity）：供应商配置的顶层 body 扩展（如 prompt_cache_key）
    request_extensions: dict[str, str] | None = None
    request_extensions_render: Callable[[Mapping[str, str]], dict[str, str]] | None = None
    # 2026-10-21（TTL）：供应商显式缓存配置（OpenAI options / Claude ttl）
    prompt_cache: dict | None = None
    # LLM 连接细节（2026-09-16 R1——构造单源）：SDK 超时/重试——此前仅有
    # 子代理构造路径可传（本处不可配——参数面漂移过）；默认单源 llm.constants
    timeout: float = DEFAULT_TIMEOUT_S
    max_retries: int = DEFAULT_MAX_RETRIES
    # 异步执行（2026-08-03——开发者友好：BuildConfig 官方通道，无需装配后手工赋值）
    default_async: bool = False  # 全局默认异步（工具级 ToolDef.background 覆盖）
    background_runner: Any = None  # 后台任务容器（None = 无后台能力，background 工具降级同步）
    # 后台任务等待语义（2026-08-05——"wait_all" | "detach"；见 AgentLoop.wait_policy）
    wait_policy: str = "wait_all"
    # 崩溃回收（2026-09-14）：未送达内容回收 + 重发（内核接口透传）。
    # recycle_max_per_turn=None = 内核默认（DEFAULT_RECYCLE_MAX_PER_TURN=2）；
    # 产品 toml [agent] recycle_max_per_turn → 装配层解析后经本字段传入；
    # 0 = 禁用回收（错误直接终止本轮——语义与用户取消分离）
    recycle_enabled: bool = True
    recycle_max_per_turn: int | None = None
    #: 请求投影历史清理（PLAN-000073；`[context.cleanup]` 解析后显式传入）。
    #: None = core 默认关闭（平台零约定）；产品装配显式传入。
    cleanup: CleanupSettings | None = None
    # 提示词可配置（内置默认提示词均可传入覆盖，装配期静态——缓存安全）
    summary_prompt: str | None = None            # → CompactionPolicy（摘要提示词）
    # 摘要器注入（S3 2026-09-24——Summarizer 协议；None = 平台默认
    # LLMSummarizer（llm_client 存在时）；产品经通道 C 适配器
    # SystemModelSummarizer 注入——摘要请求单源）
    summarizer: Any = None                       # → CompactionPolicy
    # **回合后置语义**注入（2026-10-13——产品经装配注入；平台零约定，只调用）。
    # 签名 `after_turn(*, session, messages_log, session_id, session_mgr) -> None`。
    # 由 `orch/turn.run_turn` 在回合**收尾之后**调用一次（异常不外溢：后置语义
    # 失败绝不影响回合结果，仅可见告警）。
    # 为什么放在平台回合函数里而不是各展示面自己调：**接线漂移**是本项目反复踩过的
    # 坑——会话自动命名（`product/orch/auto_title.py`）曾在**服务面**显式调用、而
    # CLI 三条回合路径（交互 / `--task` / `--exec`）**全漏** ⇒ 功能在 CLI 完全失效
    # （2026-10-13 用户报障）。注入到 `components` 后，**凡经 `run_turn` 的面自动具备**
    # （各面零调用点改动 ⇒ 结构上无法漏）。
    after_turn: Any = None                       # → AgentComponents（run_turn 消费）
    loop_messages: dict | None = None            # → AgentLoop（反馈消息，见 DEFAULT_LOOP_MESSAGES）
    env_block: str | None = None                 # → Session.create（环境块模板）
    env_cache_dir: Path | None = None            # → Session.create（环境快照缓存目录；None=仅内存）
    # 文件变更监视（平台 FileWatcher——路径显式；产品侧计算指令文件/记忆目录；
    # None = 不监视）
    watched_files: list[Any] | None = None
    reminder_templates: dict | None = None       # → FileWatcher（提醒文案）


# ============================================================
# 装配结果
# ============================================================

@dataclass
class AgentComponents:
    """Agent 装配结果——所有组件的引用 + 启动信息。

    属性说明：
        adapter: 协议适配器
        llm: LLM 客户端
        tools: 工具注册表
        session: 缓存友好会话（系统消息已组装）
        context: 缓存友好上下文管理器
        compaction: 上下文压缩策略
        loop: Agent 主循环
        mcp_manager: MCP 管理器
        skill_manager: Skill 管理器
        cost_tracker: 成本跟踪器
        file_watcher: 文件变更监视器（watched_files；变更时轻量提醒，
            不修改 system；None = 未启用）
        checkpoint: 快照仓库引用（产品装配回填——平台不创建；None = 无）
        discovered_skills: 发现的 Skill 列表
        mcp_results: MCP 服务器启动结果 [(name, ok, error_msg), ...]
    """

    adapter: ProtocolAdapter
    llm: LLMClient
    tools: ToolRegistry
    session: Session
    context: ContextManager
    compaction: CompactionPolicy
    loop: AgentLoop
    safety_checker: Any
    cost_tracker: CostTracker
    # 带默认值字段（2026-08-24——MCP/skill 经参数注入——类型 Any 避免
    # orch 依赖 builtin——置于无默认字段之后——dataclass 顺序约束）
    mcp_manager: Any = None
    skill_manager: Any = None
    file_watcher: Any = None  # FileWatcher（watched_files 监视）
    checkpoint: Any = None  # 快照仓库（产品装配回填；git 不可用时 None）
    #: 快照降级原因（`[snapshot].on_failure="skip"` 时非空；启动警告/命令面用）
    snapshot_unavailable_reason: str = ""
    hot_reload_manager: Any = None  # 2026-08-24（tools 级热重载——None = 关闭）
    discovered_skills: list = field(default_factory=list)
    mcp_results: list = field(default_factory=list)  # [(name, ok, error_msg)]
    # 用户工具名（2026-08-18——[tools] paths 注册的工具——展示层反馈用）
    user_tools: list = field(default_factory=list)
    # 回合后置语义（2026-10-13——产品装配注入；`run_turn` 回合收尾后调用一次。
    # 详见 `BuildConfig.after_turn`：接线一次即覆盖**所有**经 `run_turn` 的展示面）
    after_turn: Any = None
    #: D2（2026-10-16）：用户通道**注入文案表**（`[prompts].inject_messages`
    #: 解析结果——与 `BuildConfig.inject_messages` 同源同值）。
    #: 为什么在装配结果上再暴露一次：面侧（CLI / 服务面 / 工具包）手里是
    #: `components`——它们统一经 `getattr(components, "inject_messages", None)`
    #: 取值后**透传**给消费点（回合边界刷新 / 目标注入等），**不自己读 toml**
    #: （toml 是原始全局节，装配用的是并层结果 ⇒ 自读即第二条读取路径 + 口径
    #: 不一致）。平台侧零约定：本字段只是"装配产物"，平台不解释它。
    inject_messages: dict = field(default_factory=dict)
    #: 产品渲染上下文（2026-10-21 affinity）：/provider /model 切换时，
    #: model_state 用它重建 header/request_extensions 渲染器——避免从
    #: 静态供应商切到 `{affinity_key}` 供应商时把模板原样发出。
    render_ctx: Any = None
    #: 缓存保活器（2026-10-21 TTL-002；产品装配创建，默认 off/惰性）。
    cache_keeper: Any = None


# ============================================================
# 总装工厂
# ============================================================

def build_loop(*, llm, context, tools, max_turns=None, safety_checker=None,
               compaction=None, hooks=None, messages=None, capabilities=None,
               default_async=False, background_runner=None,
               wait_policy="wait_all",
               result_truncate_limit=DEFAULT_RESULT_TRUNCATE_CHARS,
               max_parallel_tools=DEFAULT_MAX_PARALLEL_TOOLS,
               doom_loop_warn_threshold=3,
               doom_loop_force_end_threshold=10,
               turn_notice_every=100,
               max_turns_warn_ahead=2,
               usage_sink=None,
               recycle_enabled=None, recycle_max_per_turn=None,
               inject_messages=None) -> AgentLoop:
    """AgentLoop 统一装配工厂（2026-08-19 阶段2——主/子代理同一构造路径）。

    背景（合并方案）：主代理 build_agent 与子代理 run_subagent 各自构造
    AgentLoop——12 参数 9 同构 + 5 处细微分叉（max_turns 兜底 30 vs 20/
    wait_policy/result_truncate_limit 写法等）——漂移类 bug 的根源。本
    工厂参数化全部字段——默认值单源——继承项/构建项显式契约（子代理
    传 safety/compaction 管理边界共享实例 + default_async/截断（配置级
    同源——非运行值）；主代理传装配解析值）。

    Args:
        llm/context/tools: 核心三件（必填）
        max_turns: 轮次上限（None = AgentLoop 内置默认——主代理装配恒传
            解析值；子代理传配置链结果）
        safety_checker/compaction/hooks/messages/capabilities: 运行配置
        default_async: [tools] 异步执行开关（主代理装配解析；子代理继承
            父装配产物——同配置源）
        background_runner: 后台容器（主代理传装配 runner；子代理传自己的
            独立 runner）
        wait_policy: 等待语义（主代理 CLI=detach/子代理=wait_all——调用
            方按实例场景显式传——无隐含默认差异）
        result_truncate_limit: 工具结果截断（默认单源
            DEFAULT_RESULT_TRUNCATE_CHARS——主/子一致；0=禁用）
        max_parallel_tools: 并行工具执行线程数（默认单源
            `DEFAULT_MAX_PARALLEL_TOOLS`=4——主代理传 `[agent]
            max_parallel_tools` 解析值；子代理不传 = 出厂默认）
        doom_loop_warn_threshold: 连续相同工具调用警告阈值（0=禁用）
        turn_notice_every: 无上限会话的进度提示间隔（0=关闭）
        max_turns_warn_ahead: 接近 max_turns 的提前告警量（仅上限模式）
        doom_loop_force_end_threshold: 连续相同工具调用强制结束阈值（0=禁用）
        usage_sink: 用量通知回调（A′2——记账单源；直接透传 AgentLoop；
            元组语义见 AgentLoop.__init__）
        recycle_enabled/recycle_max_per_turn: 崩溃回收开关与每回合回收上限
            （2026-09-14——None = 保持内核默认；产品 toml [agent]
            recycle_max_per_turn 经装配层解析传入）
        inject_messages: 用户通道**注入文案表**（D2 2026-10-16——
            `[prompts].inject_messages` 解析结果）。平台不读配置：主代理传
            装配解析值、子代理传本层生效表（`SubAgentPolicy.inject_messages`）。
            None/空 = 内置默认（输出逐字节不变）。

    Returns:
        AgentLoop（装配完成的实例）
    """
    loop = AgentLoop(
        llm=llm,
        context=context,
        tools=tools,
        # 2026-08-19（发行包测试暴露——range(None) 崩溃）：None 回退
        # 缺省不限制（路线 A 2026-09-13——AgentLoop 0=不限；None 不直接
        # 传入——统一工厂用 0 兜底）
        max_turns=0 if max_turns is None else max_turns,
        max_parallel_tools=max_parallel_tools,
        safety_checker=safety_checker,
        compaction=compaction,
        hooks=hooks,
        messages=messages,
        capabilities=capabilities,
        default_async=default_async,
        background_runner=background_runner,
        wait_policy=wait_policy,
        result_truncate_limit=result_truncate_limit,
        doom_loop_warn_threshold=doom_loop_warn_threshold,
        doom_loop_force_end_threshold=doom_loop_force_end_threshold,
        turn_notice_every=turn_notice_every,
        max_turns_warn_ahead=max_turns_warn_ahead,
        usage_sink=usage_sink,
        # D2（2026-10-16）：注入文案表透传（内核消费 `deny_safety` /
        # `deny_user`——文案只进 user 通道/工具结果，不碰 system/tools 字节）
        inject_messages=inject_messages,
    )
    # 崩溃回收（2026-09-14）：内核接口透传（None = 保持内核默认值）
    if recycle_enabled is not None:
        loop.recycle_enabled = bool(recycle_enabled)
    if recycle_max_per_turn is not None:
        loop.recycle_max_per_turn = int(recycle_max_per_turn)
    return loop


# ============================================================
# MCP 服务器配置构建（2026-09-15——远程传输：校验 + ${ENV} 插值单源）
# ============================================================

#: `[[mcp.servers]]` owned 字段（unknown-key scoped schema）。
MCP_SERVER_KEYS: frozenset[str] = frozenset({
    "name", "command", "cwd", "environment", "timeout", "tool_timeout",
    "url", "headers",
})


def build_mcp_server_config(srv: dict) -> MCPServerConfig:
    """从 toml 原始 dict 构建 MCPServerConfig（校验 + ${ENV} 插值）。

    2026-09-15（远程传输）：`command`（stdio 子进程）与 `url`（Streamable
    HTTP 远程端点）**互斥且必居其一**；url 必须 http(s)://；headers（可选）
    的值经 ${ENV} 在**使用点（启动时）**插值——复用 providers 的插值实现
    （单源）；缺失变量显式报错（错误信息含变量名、**不含值**）。

    Args:
        srv: `[[mcp.servers]]` 原始 dict（name 已由调用方校验非空）

    Raises:
        ValueError: 字段缺失/非法/互斥冲突/环境变量缺失（信息可直接展示）
    """
    if not isinstance(srv, dict):
        raise ValueError("[[mcp.servers]] 必须是表")
    unknown = sorted(set(srv) - MCP_SERVER_KEYS)
    if unknown:
        raise ValueError(
            f"[[mcp.servers]] 未知键: {unknown}（允许: "
            f"{sorted(MCP_SERVER_KEYS)}）")
    name = str(srv["name"])
    url = srv.get("url")
    cmd = srv.get("command")

    if url is not None and cmd is not None:
        raise ValueError(
            "command 与 url 互斥（stdio 本地子进程 或 Streamable HTTP "
            "远程端点——二选一）")
    if url is None and cmd is None:
        raise ValueError(
            "缺 command 或 url（stdio 用 command 字符串数组；远程用 "
            "url = \"https://...\"）")

    if url is not None:
        if not isinstance(url, str) or not url.strip():
            raise ValueError("url 必须是非空字符串（http(s):// 端点）")
        if not url.strip().lower().startswith(("http://", "https://")):
            raise ValueError(
                f"url 必须是 http:// 或 https:// 端点——实际: {url!r}")
        headers_raw = srv.get("headers") or {}
        if not isinstance(headers_raw, dict):
            raise ValueError(
                "headers 必须是键值对表（headers = { Authorization = "
                "\"Bearer ${YOUR_TOKEN}\" }）")
        headers: dict[str, str] = {}
        for hk, hv in headers_raw.items():
            if not isinstance(hv, str):
                raise ValueError(f"headers[{hk!r}] 的值必须是字符串")
            headers[str(hk)] = resolve_env_value(
                hv, f"[[mcp.servers]] {name} headers.{hk}")
        return MCPServerConfig(
            name=name,
            command=[],
            cwd=srv.get("cwd"),
            env=srv.get("environment"),
            timeout=srv.get("timeout", MCPServerConfig.__dataclass_fields__["timeout"].default),
            tool_timeout=srv.get("tool_timeout",
                                 MCPServerConfig.__dataclass_fields__["tool_timeout"].default),
            url=url.strip(),
            headers=headers or None,
        )

    # stdio：command 类型校验（2026-08-14 P3 边角）：toml 里写成字符串
    # （command = "npx -y ..."）时 MCP 层按 command[0]/command[1:] 逐字符
    # 拆分——启动失败信息极其误导；空数组此前被上游守卫静默跳过（配置
    # 错误无痕）。启动前校验并给出明确错误。
    if not isinstance(cmd, (list, tuple)) or not cmd or \
            not all(isinstance(x, str) and x.strip() for x in cmd):
        if isinstance(cmd, str) and cmd.strip():
            raise ValueError(
                "command 必须是字符串数组（如 [\"npx\", \"-y\", "
                "\"@modelcontextprotocol/server-filesystem\", "
                "\"C:/data\"]）——字符串形式会被按字符拆分")
        raise ValueError(
            "command 必须是非空字符串数组，且元素为非空字符串")
    return MCPServerConfig(
        name=name,
        command=list(cmd),
        cwd=srv.get("cwd"),
        env=srv.get("environment"),
        timeout=srv.get("timeout", MCPServerConfig.__dataclass_fields__["timeout"].default),
        tool_timeout=srv.get("tool_timeout",
                             MCPServerConfig.__dataclass_fields__["tool_timeout"].default),
    )


# ============================================================
# build_agent（主代理完整装配——2026-08-19 阶段2 起用 build_loop 构造循环）
# ============================================================

def build_agent(config: BuildConfig | None = None, **overrides: Any) -> AgentComponents:
    """根据配置装配一个可运行的 Agent 组件集合。

    设计原理：
    - 组件组装集中在编排层，所有入口（CLI/WebUI/API/脚本）复用
    - Session 系统消息一次性组装，session_id 注入 adapter（promptCacheKey）
    - MCP 服务器启动失败不阻断 Agent 启动（记录结果由调用方展示）
    - Skill 目录发现后注入 context（持久注入，不修改系统消息）

    参数：
        config: 构建配置（None 时全部使用默认值）
        **overrides: 便捷覆盖项（等价于 config 字段赋值，例如 build_agent(api_key="sk-x")）

    返回：
        AgentComponents 实例

    异常：
        ValueError: API Key 为空
    """
    cfg = BuildConfig()
    if config is not None:
        # 合并显式配置与覆盖项
        for k, v in config.__dict__.items():
            if v is not None:
                setattr(cfg, k, v)
    for k, v in overrides.items():
        if v is None:
            continue
        if not hasattr(cfg, k):
            # A5（2026-10-16）：**未知参数必须可见**——此前 `hasattr` 为假时
            # 静默丢弃（`build_agent(context_win=100)` 什么都不发生，无告警
            # 无异常），与"配置错误必须可见"纪律相反。给出最近候选便于定位。
            import difflib
            _cand = difflib.get_close_matches(k, list(vars(cfg)), n=3, cutoff=0.4)
            raise ValueError(
                f"build_agent() 收到未知参数 {k!r}——BuildConfig 无此字段"
                f"（最接近: {', '.join(_cand) if _cand else '（无）'}）")
        setattr(cfg, k, v)

    # P0-6b：api_key 允许空（纯本地/自建 LLM 场景——build_agent 零配置可装配；
    # 空 key 仅真实请求时失败（懒解析），不阻断装配与原型开发）

    # 思考深度校验：档位必须 ∈ 可用列表（列表可覆盖；覆盖范围外禁止——保持列表语义）
    effort = cfg.thinking_effort if cfg.thinking_effort is not None else DEFAULT_EFFORT
    if effort not in cfg.thinking_efforts:
        raise ValueError(
            f"unknown thinking effort: {effort!r} (available: {', '.join(cfg.thinking_efforts)})"
        )

    # 1. LLM 客户端（A′3 2026-09-12——一级注入：llm 提供时跳过 adapter/
    # client 构建——测试/自定义协议/自建服务直接注入；adapter 回退属性
    # 保持 components.adapter.model 等既有访问面）
    if cfg.llm is not None:
        llm = cfg.llm
        adapter = getattr(llm, "adapter", None)
    else:
        # 构造单源（2026-09-16 R1——审计处置）：经 providers.build_llm_client
        # ——此前本处内联 build_adapter + LLMClient（三源之一；timeout/重试
        # 参数面已漂移过）；统一后主装配与子代理/运行时切换完全同源
        from deeparche.orch.providers import build_llm_client
        llm = build_llm_client(
            protocol=cfg.protocol,
            base_url=cfg.base_url,
            api_key=cfg.api_key,
            model=cfg.model,
            thinking=ThinkingConfig(enabled=cfg.thinking, effort=effort),
            max_output_tokens=cfg.max_output_tokens,
            sampling=cfg.sampling,  # 2026-08-16 A3——采样参数面
            append_suffix=cfg.append_suffix,
            headers=cfg.headers,
            headers_render=cfg.headers_render,
            headers_render_child=cfg.headers_render_child,
            request_extensions=cfg.request_extensions,
            request_extensions_render=cfg.request_extensions_render,
            prompt_cache=cfg.prompt_cache,
            timeout=cfg.timeout,
            max_retries=cfg.max_retries,
        )
        adapter = llm.adapter

    # 2. 工具注册表（内置工具通过回调注入，orch 不依赖 builtin）
    tools = ToolRegistry()
    if cfg.register_tools:
        cfg.register_tools(tools)

    # 2.1 用户工具（2026-08-18——[tools] paths 通道——配置驱动发现）：
    # 回调注入合约 register(registry, *, work_dir) -> None（W0-1
    # 2026-10-06 统一——tools_loader 加载后传入——
    # 用户文件零 import——与内置工具同款写法）；静态装配期注册——tools
    # 字节会话内稳定——缓存红线安全（R12——动态注册禁止——见规范文档 12）
    user_tools: list[str] = []
    for registrar in cfg.tool_registrars or []:
        before = set(tools.names)
        try:
            # W0-1 2026-10-06：装配期事实随注册注入（工具 fn 只能收模型
            # 参数——装配期上下文必须注册期捕获）
            registrar(tools, work_dir=cfg.work_dir,
                      tools_config=cfg.tools_config)
        except Exception as exc:
            # 注册函数执行失败——显式报错（用户显式声明的代码资产——
            # 静默失效最坏——规范文档 12 第 3 节；加载器已校验函数存在——
            # 此处是函数体运行期异常）
            raise ValueError(
                f"[tools] 用户工具注册函数执行失败: {registrar}——{exc}") from exc
        added = sorted(set(tools.names) - before)
        user_tools.extend(added)
        if not added:
            # 空注册自检（2026-08-18 定稿——配置无效果可见——与同名覆盖
            # 告警同风格：stderr warning 不阻断）
            print(f"warning: [tools] 注册函数未注册任何工具: {registrar}",
                  file=sys.stderr)

    # 3. 指令/记忆（产品约定——平台零约定：由装配方渲染后经
    # framework_prompt 注入；本层不做指令发现与记忆目录约定——
    # 见 product.orch.assembly/instructions；S3 2026-09-12）

    # 4. 会话（系统消息一次性组装，会话内字节级相同）
    session = Session.create(
        role="default",
        work_dir=cfg.work_dir,
        framework_prompt=cfg.framework_prompt,
        identity=cfg.identity_text,
        order=cfg.system_order,
        tools_description=cfg.tools_description,
        env_block=cfg.env_block,
        env_cache_dir=cfg.env_cache_dir,
        shell_notes_override=cfg.shell_notes,
        recommended_tools_override=cfg.recommended_tools,
    )
    # 注：session_id 作为 promptCacheKey 仅适用于 OpenAI Responses API 的
    # prompt_cache_key 参数，与 chat/completions 兼容端点（DeepSeek/MiMo）无关——
    # 前缀缓存由 system+历史消息的字节稳定性保证，无需显式缓存键

    # 5. 安全决策回调（2026-08-26 最终精简——最小语义）：
    # 加载链：显式注入（cfg.safety_checker）> 框架默认
    # （default_safety_checker——平台零约定：无配置路径——产品装配显式
    # 注入两级 permissions 策略；缺省语义=无规则+开关关=直接调用都能转）
    safety_checker = cfg.safety_checker
    if safety_checker is None:
        safety_checker = default_safety_checker(cfg.work_dir)

    # 6. 上下文 + 压缩
    # 上下文上限（0.8.0 审计 B1——删除 (max_output or 4096)*8 魔术公式，
    # 无官方背书不猜测）：显式配置 > 模型能力表（对齐 models.dev）> 兜底 256k
    # （2026-10-19 用户裁定：未收录模型不再退化为 0——0 会让压缩判定整体
    # 暂停；改为按 256k 估算 + 保留可见告警，提醒按真实模型配 context_window）
    context = ContextManager(system_message=session.system_message,
                             cleanup=cfg.cleanup)
    context_window = (cfg.context_window or model_context_limit(cfg.model)
                      or DEFAULT_CONTEXT_WINDOW)
    if cfg.context_window <= 0 and model_context_limit(cfg.model) <= 0:
        import warnings as _warnings
        _warnings.warn(
            f"[上下文] 模型 {cfg.model!r} 未收录于能力表且未配置 "
            f"context_window——按默认 {DEFAULT_CONTEXT_WINDOW}（256k）估算；"
            "如与实际不符请配置 [models.<模型>].context_window",
            RuntimeWarning, stacklevel=2)
    compaction = CompactionPolicy(
        max_tokens=context_window,
        tail_tokens=cfg.compact_tail,
        tail_turns=cfg.compact_tail_turns,
        # S3 2026-09-24：摘要器注入点（None = 平台默认 LLMSummarizer；
        # 产品注入通道 C 适配器——摘要请求单源，见 product/orch/assembly）
        summarizer=cfg.summarizer,
        llm_client=llm,
        soft_ratio=cfg.compact_soft,
        hard_ratio=cfg.compact_hard,
        force_ratio=cfg.compact_force,
        # 2026-10-16（审计）：四项决策参数此前硬编码在策略内 ⇒ 不可配；
        # 值由装配方解析后显式传入（平台零约定——内核不读配置）
        economy_min_tokens=cfg.compact_economy_min_tokens,
        pinned_user_policy=cfg.compact_pinned_user_policy,
        pinned_user_recent=cfg.compact_pinned_user_recent,
        pinned_user_tokens=cfg.compact_pinned_user_tokens,
        pinned_window_frac=cfg.compact_pinned_window_frac,
        tail_window_frac=cfg.compact_tail_window_frac,
        # 2026-10-19（用户裁定）：防抖上限提配置面——0 = 不限（默认）
        max_consecutive_compactions=cfg.compact_max_consecutive_compactions,
        no_response_timeout_s=cfg.compact_no_response_timeout_s,
        summary_prompt=cfg.summary_prompt,
    )

    # 7. 文件变更监视器（平台通用——路径显式传入）——hook 注册到 loop
    file_watcher = None
    if cfg.watched_files:
        from deeparche.orch.watcher import FileWatcher
        file_watcher = FileWatcher(cfg.watched_files, context,
                                   reminder_templates=cfg.reminder_templates)

    # 8. Agent 主循环（2026-08-19 阶段2——统一装配工厂 build_loop——
    # 主/子代理同一构造路径——默认值单源——分叉归零）
    # A′2（2026-09-12 记账单源）：成本跟踪器提前创建并注入 usage sink——
    # 所有经 loop 的消费路径自动记账（消费方不再手工 add——漏调恒 0 根治）
    # A′5（2026-09-12 定价 tokens-only）：未显式配置定价 → 只计 tokens
    # 不计金额（此前静默套 MiMo 汇率——跨模型成本失真）
    cost_tracker = CostTracker(pricing=cfg.pricing or ModelPricing.unpriced())

    def _cost_sink(turn_usage, last_call, elapsed, steps=None):
        """usage → cost_tracker（每回合恰一次——loop 保证）。

        steps（2026-10-11 多轨计费）：本轮**逐次调用** usage——非线性定价
        （规模档 ctx_over）必须逐次算钱；线性定价下与累计一次算价等价。
        """
        cost_tracker.add(turn_usage, elapsed=elapsed, context_sample=True,
                         last_call=last_call, steps=steps)

    loop = build_loop(
        llm=llm,
        context=context,
        tools=tools,
        max_turns=cfg.max_turns,
        # 并行工具线程数（2026-10-16 A2⑥——[agent] max_parallel_tools 映射；
        # 不透传 = 键"配了但静默不生效"）
        max_parallel_tools=cfg.max_parallel_tools,
        safety_checker=safety_checker,
        compaction=compaction,
        hooks=(cfg.hooks or []) + ([file_watcher] if file_watcher else []),
        messages=cfg.loop_messages,
        capabilities=cfg.capabilities,
        # 异步执行（2026-08-03 BuildConfig 官方通道）
        default_async=cfg.default_async,
        background_runner=cfg.background_runner,
        # 后台任务等待语义（2026-08-05——"wait_all" | "detach"）
        wait_policy=cfg.wait_policy,
        # 工具结果截断（0.8.0 审计 B7——[tools] result_truncate_limit 单源）
        result_truncate_limit=cfg.result_truncate_limit,
        # doom-loop 阈值（2026-09-13——[agent] 域配置映射）
        doom_loop_warn_threshold=cfg.doom_loop_warn_threshold,
        turn_notice_every=cfg.turn_notice_every,
        max_turns_warn_ahead=cfg.max_turns_warn_ahead,
        doom_loop_force_end_threshold=cfg.doom_loop_force_end_threshold,
        usage_sink=_cost_sink,
        # 崩溃回收（2026-09-14——[agent] recycle_max_per_turn 映射）
        recycle_enabled=cfg.recycle_enabled,
        recycle_max_per_turn=cfg.recycle_max_per_turn,
        # D2（2026-10-16）：注入文案表（`[prompts].inject_messages` 解析结果）
        # ——主循环的审批拒绝文案（`deny_safety` / `deny_user`）从这里取。
        inject_messages=cfg.inject_messages,
    )


    # 9. MCP 服务器（2026-08-24 独立化——经工厂回调创建——启动失败不阻断）
    mcp_manager = cfg.mcp_manager_factory(tools) if cfg.mcp_manager_factory else None
    # 批量启动**单源 + 并行**（2026-10-13 P1 启动优化）：此前本处 / 子实例装配 /
    # 预设激活**三处各自串行 for 循环**（同一能力三处实现——违反"路径单一"），
    # 且每个 server 4.8–5.4s 相加（实测两个 9.67s → 并行 5.81s，-40%）。
    # `build` 由本层注入 ⇒ builtin 不依赖 orch（分层方向不变）；启动失败不阻断
    # 装配——结果 `(name, ok, error)` 由调用方展示（与既有语义一致）。
    mcp_results: list[tuple[str, bool, str]] = (
        mcp_manager.start_all(cfg.mcp_servers or [],
                              build=build_mcp_server_config)
        if mcp_manager is not None else [])

    # 10. Skill 发现与工具注册（2026-08-24 方案 C——管理器实例参数注入）：
    # 技能目录不注入（可见性 = 工具描述——tools 参数常驻——永不压缩丢失）；
    # 工具族经 skill_tool_register 回调注册（CLI 提供——orch 零依赖 builtin）
    skill_manager = cfg.skill_manager
    discovered: list = []
    if skill_manager is not None:
        discovered = skill_manager.discover()
        if cfg.skill_tool_register is not None:
            cfg.skill_tool_register(tools, skill_manager)

    # 11. 成本跟踪（A′2 前移至步骤 8——usage sink 注入用；见上）
    # （原步骤 11 位置保留注释：cost_tracker 已在循环装配处创建）

    # 12. 检查点（产品约定——平台零约定：快照仓库与基线由产品装配
    # 创建并回填 components.checkpoint；S3 2026-09-12）
    checkpoint = None

    return AgentComponents(
        adapter=adapter,
        llm=llm,
        tools=tools,
        session=session,
        context=context,
        compaction=compaction,
        loop=loop,
        safety_checker=safety_checker,
        mcp_manager=mcp_manager,
        skill_manager=skill_manager,
        cost_tracker=cost_tracker,
        file_watcher=file_watcher,
        checkpoint=checkpoint,
        discovered_skills=discovered,
        mcp_results=mcp_results,
        user_tools=user_tools,
        after_turn=cfg.after_turn,
        # D2（2026-10-16）：注入文案表随装配产物下传（面侧读取单源——
        # 与 `AssemblyResult.inject_messages` 同值，二者都源自 cfg）
        inject_messages=dict(cfg.inject_messages or {}),
    )
