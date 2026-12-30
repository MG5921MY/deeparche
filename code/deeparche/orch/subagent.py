"""
子代理（Subagent）编排模块——多 Agent 调度的编排层归属。

核心语义（2026-08-19 用户定稿——最高优先级；2026-10-13 表述校准）：
**子代理 = 另一个完整的主代理实例**——与主代理**同一套装配与实现**（同一
`AgentLoop` / `ContextManager` / 工具面装配 / 会话能力 / 独立记账），
**能力与主代理相同**；它与主代理的**唯一区别是驱动通道**：它由另一个主代理
**经 `subagent` 工具**启动并操控（任务字符串进、结果字符串出）⇒ 在主代理侧
呈现为**一次普通工具调用**。

主代理对它的"管理"只覆盖**调用侧**——生命周期 / 审批上浮 / 配额 /
参数白名单（白名单是"主代理能传什么"，不是"子代理能做什么"）——**不削减能力**：

- 配置走**配置链**（类型 → 全局 → 内置），**不继承父的运行值**；
- 工具集由**子代理自身 effective config** 决定（`tool_policy`）；父侧
  invocation 只能做本次视图收窄（`only_tools` / `exclude_tools`，不存储）；
- 会话能力完整：自己的会话（`sub-…`）、`/sessions resume` 同构续接、Skill 重放、
  revert/checkpoint、成本**独立记账**（进自己的会话，不跨层汇总）；
- 唯一**排除**的是"管理工具族"（subagent 族）——属**主智能体调度职责**
  （见 `core/tools.py::clone` 的 `exclude` 说明），**不是**能力裁剪。

> ⚠️ **禁止表述**（旧语义残留——机械守卫 `scripts/check_terminology.py` 会红）：
> "简化版 / 防递归 / 恒排除 / 禁嵌套 / 环境共享 / 能力裁剪 / 共享同一状态 /
> 继承父运行值 / 镜像 finalize_turn"。看到这些词**先质疑**，不要当设计依据引用
> （2026-08-19 §五"旧注释权威化"教训；2026-10-13 该残留直接导致了"子代理会话级
> 工具状态落父会话"的错误实现）。

职责（orch 层）：
- 子代理类型注册表（toml [agents.<name>] → SubAgentConfig）
- 子代理执行：复用 core.AgentLoop——子代理 = 另一个 Agent 实例
  （对齐 smolagents managed_agents 共识：子代理与主代理同执行类）
- 生命周期管理（对齐 codex AgentControl 语义：显式创建/清理——主智能体
  管理职责）；嵌套是**普通能力**（S2 删除 allow_nested）——由各层自身
  effective config + `[tools.policy]` + `[subagent] max_depth` 决定
- 独立记账：子代理 usage/cost 进自己的会话（每层独立——不跨层汇总——
  审计清晰）

设计依据（参考项目深挖，见 docs/private/查询文档/子代理功能设计-20260802.md）：
- smolagents managed_agents：子代理 = 另一 Agent 实例（agents.py:868-890）
- kilocode task 工具：父→子 = 工具调用参数；子→父 = <task> 结构化标签包
- codex AgentControl（参考）：生命周期显式管理；审批上浮（本项目语义 =
  上浮用户交互——2026-08-19 定稿）
- openai-agents：Agent.as_tool() → Runner.run 嵌套（agent.py:917）

路线：工具即子代理（同步内嵌）——spawn+wait 合一为 run_subagent；
子代理内部可调用父工具（子代理自身 effective `[tools.policy]` 过滤）；
管理工具族（subagent 族）属父侧调度职责——子代理工具集不含（主智能体
管理——非能力裁剪——管理族是普通 runtime package；嵌套由
各层 effective policy + max_depth 决定）。

缓存安全（红线，不得违反）：
- 子代理使用全新 ContextManager（独立 system 消息）——父 system 字节零变化
- 子代理结果以工具结果文本进父上下文（add_tool_result）——无媒体/字节影响
- 子代理执行不动父 context/父 tools 注册表（子工具集 = clone 视图——统一
  构建器——原注册表零触碰）

线程安全：
- run_subagent 可能在 execute_parallel 线程池中被调用（工具 fn 在池线程执行）——
  共享状态（_active/_seq/配额/待决审批）用锁保护；confirm_handler 契约为
  同步可调用（任意线程安全）
- 子代理内部 confirm_request 审批恒上浮用户（2026-08-19 用户定稿——逐层
  向上提交到用户交互审批——父主线程 tick 弹窗——超时兜底拒绝）
"""

from __future__ import annotations

import copy
import threading
import uuid
import warnings
from dataclasses import dataclass, field, is_dataclass, replace as _dc_replace
from typing import Any, Callable

from deeparche.core.background import BackgroundRunner
from deeparche.core.context import ContextManager, restore_persistent_entries
# D2（2026-10-16）：用户通道**注入文案**单源解析器（覆盖优先/空即默认）。
# 本层只持内置默认 + 取用，不读配置——`[prompts].inject_messages` 由装配层
# 解析后经 `SubAgentPolicy.inject_messages` 显式传入（平台零约定）。
from deeparche.core.inject_texts import inject_text
from deeparche.core.loop import AgentLoop
from deeparche.core.tools import DEFAULT_RESULT_TRUNCATE_CHARS, ToolRegistry
from deeparche.core.types import CANCELLED_MARKER

# ============================================================
# 子代理系统提示词（单源；父代理可见性为零——任务描述自包含）
# ============================================================
SUBAGENT_SYSTEM_TEMPLATE = """你是 {name} 子代理（{description}）。
父代理将独立任务委托给你。你拥有独立上下文，任务描述自包含。
完成时输出最终结果文本（父代理将收到你的完整输出）。
注意：工具调用审批逐层上浮用户（父代理弹窗——同步执行同样生效）；被拒绝
即用户决策（或审批等待超时兜底——可恢复）。若结果附 [子代理审批超时] 说明
——那是父代理未处理弹窗（可恢复——父代理稍后重试即可）。请如实报告，不要
编造审批过程或推断为"用户主动拒绝"。"""

# 结构化结果单源（0.8.0 审计 B5——下沉 core：orch/builtin 共同引用，
# 消除双实现分叉；层约束下 builtin 仅可依赖 core）
# 公共再导出（2026-09-16 F10 恢复）：SUBAGENT_RESULT_TEMPLATE 为
# deeparche.orch.subagent 稳定导入面消费（tests 等）——F401 显式豁免
from deeparche.core.subagent_result import (  # noqa: E402,F401
    SUBAGENT_RESULT_TEMPLATE,
    extract_artifacts,
    format_subagent_result,
)
# 公共再导出（subagent_config 模块文档契约："subagent.py 原样 re-export
# ——deeparche.orch.subagent 导入面不变"）：parse_subagent_policy 被
# assembly/examples/tests 经本模块导入（0.50.0：parse_agent_configs 随内联
# `[agents.<name>]` 配置格式删除——不再存在）
from deeparche.orch.subagent_config import (  # noqa: F401
    SubAgentConfig,
    SubAgentResult,
    _SubagentDeny,
    merge_model_call_sections,
    normalize_subagent_label,
    parse_subagent_policy,
)
from deeparche.orch.subagent_approval import (
    ApprovalBroker,
    SubAgentApprovalService,
)
from deeparche.orch.subagent_background import SubAgentBackgroundService
from deeparche.orch.subagent_models import (  # noqa: F401
    SubAgentModelService,
    # T8 2026-10-06：**产品契约面再导出**——`product/tools/packs/config_info/`
    # `config_info_tool.py`（W1-1c 2026-10-06：实现迁入 pack——路径随迁更新）
    # 经本模块（已在 PRODUCT_PLATFORM_ALLOWED 内）取统一片段生成器，
    # 使"拒绝提示"与"配置说明书"出自**同一函数**（单一实现，不新增平台依赖）
    render_config_snippet,
)
from deeparche.orch.subagent_sessions import (
    ROSTER_STATE_KEY,
    ROSTER_TERMINAL_STATUSES,
    SubAgentRosterService,
    SubAgentSessionService,
    validate_roster_data,
)
from deeparche.orch.session import new_session_id
from deeparche.orch.session_assembler import SessionSpec
from deeparche.orch.session_lock import SessionBusy

#: 持久子代理 id 分配：reserve_sid 冲突时的最大候选尝试次数
#: （8 次耗尽 fail-visible——不退回顺序 id/root 前缀、不无限循环）
MAX_ID_ALLOC_ATTEMPTS = 8


# ============================================================
# 构造参数对象（R4-2 2026-09-18——替代 28 参手抄；嵌套 replace 只改差异）
# ============================================================
# 划分规则：
# - Deps   = 外部协作者/环境/注入数据源（"谁来执行/在哪里执行"）——嵌套只改
#   层级关联字段（parent_loop/parent_registry/background_runner/llm_factory）
# - Policy = 行为策略与提示（"怎么执行"——类型表/限额/开关/模板/账本基线）
#   ——嵌套只改 depth
# 两者 frozen；运行期可变状态（active/seq/锁/计数/待决审批）不入对象——
# 仍挂 manager 实例（frozen 不承载可变状态）。
# 归一/校验在 __post_init__（replace 亦经此——单点，不散在 __init__）。

@dataclass(frozen=True)
class SubAgentDeps:
    """子代理协作者与环境（装配注入；嵌套经 dataclasses.replace 派生）。"""

    parent_loop: Any = None
    parent_registry: Any = None
    # 0.50.0 Phase 4（D19/I6）：子代理能力底 = **定义池**（全量定义），
    # 不是父代理当前视图。嵌套 manager 原样继承同一个定义池；parent view
    # 不参与子能力集。空 ⇒ 仅第三方/内核调用回退 parent_registry（唯一来源）。
    definition_pool: Any = None
    # 0.50.0 Phase 3：子实例 scoped registry 构建器（产品注入；平台零依赖
    # 回退到底层 clone+policy）。签名 `(cfg, policy, source) -> ToolRegistry`。
    capability_scope_builder: Callable[..., Any] | None = None
    session_mgr: Any = None
    # 父会话 id 静态回退（动态当前上下文经 product 的 session_id_getter 解析）
    parent_session_id: str = ""
    # 后台执行容器（None = 后台不可用）
    background_runner: Any = None
    # 子代理模型覆盖时重建 LLM（None = 连接继承——协议/端点/凭证环境级）
    llm_factory: Callable[[], Any] | None = None
    # 模型选择数据源（双段解析/档位校验/定价——装配层解析产物）
    providers: dict = field(default_factory=dict)
    toml_config: dict = field(default_factory=dict)
    cost_presets: dict | None = None
    active_spec: Any = None
    # 轮次快照回调（完整实例语义——子代理会话 view_count 回退能力；
    # 装配层注入——平台零产品依赖）
    snapshot_recorder: Callable[[dict, int], None] | None = None
    # 轮次开始快照回调（PLAN-000500 G1：与 recorder 成对；任何子代理
    # turn 都必须先 capture start，否则该轮记为 gap——不得静默降级）
    snapshot_begin: Callable[[dict, int], None] | None = None
    # hooks 加载回调（嵌套子代理 hooks spec 解析——产品注入；None = 跳过）
    hooks_loader: Callable[[list[str], str], list] | None = None
    # 智能体级实例接线回调（W0-2 2026-10-06——本卡新增；与 hooks_loader
    # 同族同模式：配置 spec 由产品解析、orch 只调用——orch 零产品依赖）。
    # 签名 `loader(loop, registry, cfg, *, work_dir) -> teardown|None`：
    #   - registry: **子**工具视图（clone——父注册表零触碰）：装载 skills/
    #     tools/mcp 声明；
    #   - loop: **子**实例（父 loop 零触碰）：装配智能体级 model_calls
    #     （effective section 表——须为**子实例独立**摘要器/服务，父实例
    #     被 clone 共享，原地更新会外溢父会话）；
    #   - 返回值非 None ⇒ 由 `close` 调用（子实例自有资源回收——如子级 MCP
    #     连接）。None = 子实例不装载智能体级提示/能力。
    agent_instance_loader: Callable[..., Any] | None = None
    # 子实例工作区上下文加载回调（W0-3 2026-10-06——本卡新增；与 hooks_loader/
    # agent_instance_loader 同族同模式：**约定由产品解析、orch 只调用**——orch
    # 不发现 AGENTS.md、不读工作区文件）。
    # 签名 `loader(work_dir, template) -> (text, watched)`：
    #   - text: 按 `template`（= 该子实例**生效**的
    #     `[prompts].instructions_template`，含智能体级覆盖）渲染的工作区指令
    #     文本；空串/None ⇒ 不注入（无指令文件）；
    #   - watched: 交给平台 FileWatcher 的监视路径列表（指令文件）——子实例的
    #     `reminder_templates` 逐轮提醒据此消费（见 `_phase_build_child`）。
    # None = 子实例不注入工作区指令、不建 FileWatcher（＝本卡之前行为）。
    workspace_loader: Callable[..., Any] | None = None
    # 子实例**产品工具面装配**回调（2026-10-13 F3——与 hooks_loader /
    # agent_instance_loader / workspace_loader 同族同模式：**约定由产品解析、
    # orch 只调用**——orch 不解释注册了什么）。
    # 签名 `assembler(registry, *, session_id, context) -> None`：
    #   - registry: **新建的空**注册表——产品把自己那套工具面注册进去；
    #   - session_id: **本子实例自己的会话 id**（`sub-<12hex>`）——
    #     产品据此绑定"会话级状态"等**实例相关**取值；
    #   - context: **本子实例的** `ContextManager`（子实例上下文绑定；
    #     主实例上下文零触碰）。
    # 为什么需要：子实例的其它每个面都是**新建/配置链解析**的（上下文、压缩、
    # hooks、capabilities、LLM 绑定、skills/tools/mcp、工作区指令），只有产品
    # 基础工具面此前是"父视图 clone" ⇒ **共享父实例闭包** ⇒ 子代理的
    # 会话级工具状态（todo/goal）与 agent 级 persistent 都落到**父**会话。
    # 注入后：在**定义池**上按子实例重注册，再由 scoped builder 按子代理自身
    # effective config 构建（0.50.0 Phase 4：父视图不是能力底）。
    child_tools_assembler: Callable[..., Any] | None = None
    # subagent 工具注册回调（嵌套 manager 用——展示层提供 register_subagent_tool）
    tool_register: Callable | None = None
    # 工作区基准（hooks 相对路径解析——与主代理同 loader）
    work_dir: str = ""
    # 审批审计回调（T3-P1 2026-10-10——与 hooks_loader/workspace_loader 同族：
    # **约定由产品实现、orch 只调用**；orch 不落盘、不知审计路径——
    # `orch/approval.py::write_audit_line` 明示"平台零约定"）。
    # 签名 `hook(event, decision) -> None`：
    #   - event: confirm_request 事件（工具名/参数摘要）；
    #   - decision: 契约枚举值（当前用于子代理审批**超时**的 "timeout"——
    #     该值因 loop 三值契约被上层降级为 deny，若不在此上报即与"被拒"同形）。
    # None = 不上报（＝本卡之前行为）。
    approval_audit: Callable[..., Any] | None = None
    # P3 2026-10-22：会话装配器（orch 协议；唯一实现 product.ProductSessionAssembler）。
    # 缺失 ⇒ 子代理创建 fail-visible（禁止手工装配回退——用户裁决 C）。
    assembler: Any = None
    # 本 manager 所属会话的**自身** id（动态当前上下文基准；根=当前主会话
    # id；嵌套 manager=创建它的子代理 id）。空 ⇒ 回落 parent_session_id。
    session_id: str = ""
    # 动态当前上下文 getter（产品 /sessions resume、/new、/agent 切换后
    # 无需 rebind/重绑补丁；None = 回落到静态 parent_loop/session_id）
    parent_loop_getter: Callable[[], Any] | None = None
    session_id_getter: Callable[[], str] | None = None
    # 根会话 id 动态源（根 manager 当前 root 随主会话切换；嵌套层显式清空
    # ——固化创建时 computed root。None/空 ⇒ 回落静态 root_session_id）
    root_session_id_getter: Callable[[], str] | None = None
    # 名单状态 store 注入（None = manager 私有 InMemoryStateStore——per-scope
    # 默认不共享全局 store；产品阶段 2 可注入持久化 StateStore）
    state_getter: Callable[[], Any] | None = None
    # 根会话 id（静态回退/嵌套固化树根；空 ⇒ 回落当前 parent/session_id）
    root_session_id: str = ""
    # 祖先链 root..直接父（仅落入 checkpoint 审计元数据；不用于授权）
    lineage: tuple[str, ...] = ()
    # M1.1：父会话 scope（子 scope 的 owner 链；None = 未接入）
    scope: Any = None
    # P7.7：父会话 effective 审批策略（显式捕获，不由子 workdir/reason 反推）
    parent_approval_mode: str | None = None
    parent_approval_source: str = ""
    # 子 checker 的权限根；空 = deps.work_dir（产品装配无独立子 workdir）
    approval_work_dir: str = ""
    # 父 workdir（实时父策略/组合审计的根）
    approval_parent_work_dir: str = ""
    # 产品注入：builder(child_work_dir, parent_policy_getter) -> checker
    # （0.50.0 Phase 4：invocation 不再参与审批；无 granted/force-ask）
    approval_checker_builder: Callable[..., Any] | None = None
    # 实时父策略 getter：(effective_mode, source)；None = 静态/旧调用
    approval_policy_getter: Callable[[], tuple[str | None, str]] | None = None
    # S3：树级审批单源（root manager 创建；嵌套 manager 原样继承同一实例）。
    # None = 本 manager 为根（__init__ 创建 ApprovalBroker）。
    approval_broker: Any = None
    # P1 R2：子代理 live feed 注册 sink（产品注入；鸭子类型
    # `register(feed, *, work_dir, owner) / unregister(feed)`——orch 不 import
    # product；嵌套经 dataclasses.replace 原样继承；None = 不注册 Host）
    live_feed_sink: Any = None

    def __post_init__(self) -> None:
        # 归一（构造单点——replace 亦经此）：None 容器 → 空容器（读取面
        # 免判空——与旧 __init__ 行为逐字节一致）
        object.__setattr__(self, "providers", self.providers or {})
        object.__setattr__(self, "toml_config", self.toml_config or {})
        object.__setattr__(self, "work_dir", self.work_dir or "")


@dataclass(frozen=True)
class SubAgentPolicy:
    """子代理行为策略与提示（类型表/限额/开关/模板/账本基线）。"""

    configs: dict[str, SubAgentConfig] = field(default_factory=dict)
    # 创建闸（[subagent] enabled）：false 不移除工具/manager，只拒绝创建新 child。
    enabled: bool = True
    # 子代理树最大深度（[subagent] max_depth——默认 3；0 = 不限）。
    # depth >= max_depth 时创建调用 denied；工具 schema/描述不随 depth 变化。
    max_depth: int = 3
    # 父侧调用许可（parse_subagent_policy 产物；0 = 不限制——2026-10-19 用户
    # 裁定：max_concurrent 默认 0 = 不限；想设上限者显式配）
    max_concurrent: int = 0
    max_total: int = 0
    # 子代理工具参数 max_turns 上限（0 = 不限制——>0 才生效；只约束工具
    # 参数——类型/全局 [agent] max_turns 属用户手写信任面）
    max_turns_max: int = 0
    # 子代理 system 模板（None = 内置 SUBAGENT_SYSTEM_TEMPLATE；占位符
    # {name}/{description} 由框架填充——缺占位符构造即报错）
    subagent_system_template: str | None = None
    # subagent_wait 缺省等待超时毫秒（0=无限；默认 1 小时——与
    # background_timeout（停滞检测秒）语义区分）
    wait_timeout_ms: int = 0
    # 子代理独立 runner 停滞检测超时（[subagent] wait_timeout——秒）
    # 2026-10-19（用户裁定）：3600.0 → 0（**0 = 无限**）——停滞检测 1 小时会
    # 误杀长任务；逃生手段 = 用户取消（wait_all 路径有 cancel_check）
    background_timeout: float = 0.0
    # 审批等待上限（秒）——**None = 永不超时（默认；T3-P2 用户裁定 2026-10-10）**。
    # 与 `background_timeout`（停滞检测）**语义分离**：审批是"等人/等别的 agent
    # 作答"，默认无限等（渠道矩阵单源：CLI 渠道无超时语义）；超时语义只存在于
    # **显式配置**处——渠道侧（飞书 300s / webui toml）自带，本字段供测试与
    # 嵌入方显式收窄。未决审批的逃生门 = 取消/停机 `cancel_all_pending()`。
    approval_timeout_s: float | None = None
    # 当前实例深度（根=0——子=父+1；调用门用 depth >= max_depth；展示同源）
    depth: int = 0
    # 模型选择能力（2026-10-19 用户裁定默认 True——**允许模型申请**换模型/调档；
    # 候选模型可用 `[subagent] model_allowlist` / `model_denylist` 收窄）
    allow_model_change: bool = True
    # 完整实例配置链（全局层兜底——类型配置未声明时回退；不继承父运行值）
    global_hooks: list[str] | None = None
    global_max_turns: int | None = None
    global_title_prompt: str | None = None
    # [prompts] 全局节（D25：类型提供 → **整表覆盖**；未提供 → 本层）。
    # 生效范围为**该智能体自身的调用**（子实例 system/循环反馈/摘要/标题 +
    # 其嵌套子代理的模板），不外溢父会话（下方 _child_policy 派生新对象）。
    global_prompts: dict | None = None
    # [model_calls] 全局基线（D25 修正：类型按 section 覆盖，未出现者继承）。
    global_model_calls: dict | None = None
    #: 全局 `[tools.policy]`（PolicySpec 由产品层解析后显式传入；orch 不解释
    #: 产品策略语义）。子代理视图 = 本层 + 类型 tool_policy 的 effective。
    global_tool_policy: Any = None
    # D2（2026-10-16）：用户通道**注入文案表**（`[prompts].inject_messages`）。
    # 为什么放 Policy 而不是 Deps：按上方构造参数对象的划分规则，Deps 承载
    # "外部协作者/环境"，Policy 承载"行为策略与**提示/模板**"；同为 `[prompts]`
    # 来源的三项（`global_prompts` / `global_title_prompt` /
    # `subagent_system_template`）已全部落在 Policy
    # ——本表与它们同一配置面、同一"装配解析 → 显式传入"通道。
    # 本层只在生成**模型可见文案**处取用（键 `subagent_approval_timeout` /
    # `subagent_approval_unavailable`）；文案只进 user 通道/工具结果，不碰
    # system/tools 字节。None = 未配置（消费方各自回退内置默认）。
    inject_messages: dict | None = None

    def __post_init__(self) -> None:
        # 归一/校验（构造单点——replace 亦经此）
        object.__setattr__(self, "max_concurrent",
                           max(0, int(self.max_concurrent or 0)))
        object.__setattr__(self, "max_total", max(0, int(self.max_total or 0)))
        object.__setattr__(self, "max_turns_max",
                           max(0, int(self.max_turns_max or 0)))
        # max_depth 负数/非法 fail-visible（0 = 不限——显式合法值）
        if isinstance(self.max_depth, bool) or not isinstance(self.max_depth, int):
            raise ValueError(
                f"SubAgentPolicy.max_depth 必须是 >=0 的整数（0 = 不限），"
                f"实际 {self.max_depth!r}")
        if self.max_depth < 0:
            raise ValueError(
                f"SubAgentPolicy.max_depth 不能为负数（0 = 不限），"
                f"实际 {self.max_depth!r}")
        object.__setattr__(self, "enabled", bool(self.enabled))
        object.__setattr__(self, "global_hooks", list(self.global_hooks or []))
        tpl = self.subagent_system_template or SUBAGENT_SYSTEM_TEMPLATE
        if "{name}" not in tpl or "{description}" not in tpl:
            raise ValueError(
                "[prompts] subagent_system_template 必须包含 {name} 与 "
                "{description} 占位符（子代理名称/描述由框架填充）")
        object.__setattr__(self, "subagent_system_template", tpl)


@dataclass(frozen=True)
class SubAgentAssemblyPayload:
    """子代理装配负载（P3——orch 构造，产品 assembler 机械消费）。

    策略/文本/模型解析在 orch 完成；产品 assembler 只负责把运行时对象
    装起来（Context/Loop/Tools/Tracker/Runner/agent loader），不重新解释配置。
    """
    cfg: SubAgentConfig
    cfg_eff: SubAgentConfig
    prompts: dict
    policy: SubAgentPolicy
    deps: SubAgentDeps
    llm: Any
    parsed_spec: Any = None
    parsed_model: str | None = None
    effective_spec: Any = None
    capabilities: dict | None = None
    pricing: Any = None
    max_turns: int | None = None
    safety_checker: Any = None
    #: 本次调用的视图收窄（不存储、不跨 resume、不改运行期；只允许工具级）。
    #: 缺省 None = 不收窄；() = 空集/不排除；与子代理 effective policy 合并。
    only_tools: tuple[str, ...] | None = None
    exclude_tools: tuple[str, ...] = ()
    #: P-A：子 scope 的 late-bound manager provider（包注册面先建，执行时解析
    #: 当前 child manager；避免 child scope 与 manager 构造顺序冲突）。
    subagent_manager: Any = None
    hooks_enabled: bool = True
    #: P3 2B：是否持久化（False = 无状态——不建 events.jsonl/不写索引）
    persist: bool = False
    #: P3 2B：续接事件（None = 全新）；由 SubAgentSessionService 装载。
    restore: Any = None
    #: 本次 run_subagent/子运行实例的 owner token（子会话写租约归属；每次新枚）。
    writer_owner: str = ""


@dataclass(frozen=True)
class ChildBuild:
    """_phase_build_child 的返回包（factory 后置嵌套 manager 用）。"""
    system: str
    context: Any
    loop: Any
    runner: Any
    manager: Any
    tracker: Any
    tools: Any
    event_journal: Any = None
    scope: Any = None


@dataclass
class _DriveState:
    """_drive 轮级收集状态（R4-3 2026-09-19 拆分提取——纯搬移）。

    字段语义与原 _drive 局部变量一一对应（见 _drive 注释与各阶段方法）：
    outputs/usage/status/tool_calls/sync_denied_notes/current_parts/
    msg_log/final_content。
    """

    # 轮叙述/终稿/错误收集（见 _drive_handle_*——原 outputs 局部）
    outputs: list[str] = field(default_factory=list)
    # 回合总 usage（done 事件快照——结构回传）
    usage: Any = None
    # 终态（"ok" | "error"）
    status: str = "ok"
    # 实际工具调用记录（2026-08-03——防幻觉可追溯）：父代理/用户可辨别
    # 子代理真实执行 vs 编造（子代理无工具时模型可能幻觉编造执行过程）
    tool_calls: list[str] = field(default_factory=list)
    # 同步模式拒绝说明（2026-08-03——防"denied by user confirmation"误读）
    sync_denied_notes: list[str] = field(default_factory=list)
    # 2026-08-13（复审副作用 1）：轮级收集——text 增量先进当前轮缓冲，done
    # 时该轮完整文本入 outputs（三态见 _drive_handle_done）
    current_parts: list[str] = field(default_factory=list)
    # 消息收集（2026-08-19 阶段3 合并单源 core/log.SessionLog——持久化落盘源；
    # 主代理同一实现——tool_calls 带 reasoning_content 防续接 400）
    msg_log: Any = None
    # 落盘 assistant 消息用（未装饰终稿——None = 无终稿）
    final_content: str | None = None
    # T2 进度快照（2026-10-04——后台任务专用；None = 无进度对象——同步调用）
    progress: Any = None


class SubAgentManagerRef:
    """Late-bound child manager provider（P-A）。

    builtin:subagent 是普通 runtime package：子 scope 构建时包必须先注册工具
    面，而嵌套 `SubAgentManager` 依赖该 scope 的 loop/tools 才能构造。本类
    只承载注册期需要的元数据（类型表/开关/文案，均来自同一 `SubAgentPolicy`），
    执行期经 `__getattr__` 解析到**已绑定**的当前 child manager——单一工具面，
    不复制 manager、不产生第二注册路径。
    """

    def __init__(self, policy: "SubAgentPolicy") -> None:
        self._policy = policy
        self._manager: Any = None
        self._lock = threading.Lock()

    def bind(self, manager: Any) -> None:
        with self._lock:
            self._manager = manager

    def _bound(self) -> Any:
        manager = self._manager
        if manager is None:
            raise RuntimeError(
                "子代理管理工具执行时 manager 尚未绑定（late-bound provider "
                "必须在子 scope 构建完成后立即 bind）")
        return manager

    def resolve(self, subagent_type: str | None) -> SubAgentConfig | None:
        if not subagent_type:
            if not self._policy.configs:
                return None
            return next(iter(self._policy.configs.values()))
        return self._policy.configs.get(subagent_type)

    def list_types(self) -> list[str]:
        return sorted(self._policy.configs)

    @property
    def allow_model_change(self) -> bool:
        return self._policy.allow_model_change

    @property
    def inject_messages(self) -> dict | None:
        return self._policy.inject_messages

    def creation_denial(self) -> str | None:
        return self._bound().creation_denial()

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__"):
            raise AttributeError(name)
        return getattr(self._bound(), name)


class SubAgentGate:
    def __init__(self, manager):
        self._manager = manager

    def __getattr__(self, name):
        if name == "_manager":
            raise AttributeError(name)
        manager = object.__getattribute__(self, "_manager")
        try:
            return object.__getattribute__(manager, name)
        except AttributeError:
            return manager.__getattr__(name)

    def __setattr__(self, name, value):
        if name == "_manager":
            object.__setattr__(self, name, value)
        else:
            setattr(object.__getattribute__(self, "_manager"), name, value)

    def resolve(self, subagent_type: str | None) -> SubAgentConfig | None:
        """解析子代理类型（None = 缺省第一个配置）。

        Args:
            subagent_type: 子代理类型名

        Returns:
            SubAgentConfig；未知类型/无配置时 None
        """
        if not subagent_type:
            if not self._policy.configs:
                return None
            return next(iter(self._policy.configs.values()))
        return self._policy.configs.get(subagent_type)

    def creation_denial(self) -> str | None:
        """创建闸统一判据（enabled / max_depth）；None = 允许创建。

        调用必须在配额/供应商解析/子装配之前；返回文本是模型可见的可操作
        说明（含当前 depth/max_depth）。工具 schema 不随本结果变化。
        """
        policy = self._policy
        if not policy.enabled:
            return (
                "已拒绝：子代理已禁用（[subagent] enabled=false）——"
                "本次不创建子代理、不消耗配额；既有子代理的 "
                "list/status/cancel/session 管理仍可用。"
                "如需启用请用户配置 [subagent] enabled=true。\n"
                + render_config_snippet("subagent", {"enabled": True}))
        if policy.max_depth > 0 and policy.depth >= policy.max_depth:
            return (
                f"已拒绝：子代理嵌套深度已达上限（当前 depth={policy.depth}，"
                f"max_depth={policy.max_depth}）——本层不能再创建子代理；"
                "任务由本层直接完成。如需更深层级请用户调整 "
                "[subagent] max_depth（0 = 不限）。\n"
                + render_config_snippet(
                    "subagent", {"max_depth": policy.max_depth + 1}))
        return None

    def _raise_deny(self, status: str, output: str) -> SubAgentResult:
        """构造拒绝结果并抛出哨兵（阶段内统一出口）。"""
        raise _SubagentDeny(SubAgentResult(
            status=status, output=output, subagent_id="", depth=0))

    def _validate_tool_args(self, max_turns, label, only_tools,
                            exclude_tools):
        """校验 max_turns / label / only_tools / exclude_tools（0.50.0 Phase 4）。

        失败一律 raise _SubagentDeny（可感知提示——申请/纠错模式）。

        - max_turns：>=0 整数（0 = 本次不限制）；[subagent] max_turns_max > 0
          时超限拒绝（提示上限）
        - label：1-128 Unicode 字符、无控制字符（去空白；空/纯空白=无标签）
          → 返回规范化值
        - only_tools：可选字符串数组；缺省 = 不收窄；[] = 空集（本次无工具）
        - exclude_tools：可选字符串数组；缺省/[] = 不追加排除（exclude 胜出）
        - invocation 只允许工具级过滤，不校验“宇宙”（只收紧子代理自带视图，
          不新增能力；未知项由视图过滤自然剔除并告警）。
        """
        if max_turns is not None:
            if (isinstance(max_turns, bool) or not isinstance(max_turns, int)
                    or max_turns < 0):
                self._raise_deny(
                    "denied",
                    f"max_turns 非法（{max_turns!r}）——须为 >=0 的整数（0 = 不限制）")
            if self._policy.max_turns_max > 0 and max_turns > self._policy.max_turns_max:
                self._raise_deny(
                    "denied",
                    f"max_turns={max_turns} 超过上限 {self._policy.max_turns_max}"
                    f"（[subagent] max_turns_max——如需更大请用户调整配置；0=不限）")
        norm_label = None
        if label is not None:
            try:
                norm_label = normalize_subagent_label(label, allow_none=True)
            except ValueError as exc:
                self._raise_deny("denied", f"label 非法——{exc}")
            if not norm_label:
                norm_label = None

        def _parse_tool_list(value, key: str) -> tuple[str, ...] | None:
            if value is None:
                return None
            if (not isinstance(value, list)
                    or not all(isinstance(t, str) for t in value)):
                self._raise_deny(
                    "denied", f"{key} 非法——须为工具名数组")
            names: list[str] = []
            for item in value:
                name = item.strip()
                if not name:
                    self._raise_deny(
                        "denied", f"{key} 含空工具名——请移除空项")
                if name not in names:
                    names.append(name)
            return tuple(names)

        only = _parse_tool_list(only_tools, "only_tools")
        exclude = _parse_tool_list(exclude_tools, "exclude_tools") or ()
        return norm_label, only, exclude

    def _build_child_checker(self):
        """子代理 checker：继承父 effective mode + 子 workdir 规则。

        0.50.0 Phase 4（D22）：invocation 只是视图收窄，不参与审批；不动态
        授权、不 force-ask。审批由子代理自身 permissions.toml（叠加父会话
        effective mode）决定。无 builder 的第三方 harness 沿用父 checker。
        """
        builder = getattr(self._deps, "approval_checker_builder", None)
        if builder is not None:
            work_dir = (getattr(self._deps, "approval_work_dir", "")
                        or self._deps.work_dir)
            return builder(
                str(work_dir or ""),
                getattr(self._deps, "approval_policy_getter", None),
            )
        return getattr(self._parent_loop(), "safety_checker", None)

    def _phase_gate_and_load(self, subagent_type, subagent_id, persistent,
                             model, thinking_effort, fresh_id, *,
                             owner_id: str = "",
                             claim_box: dict | None = None):
        """门控+装载段（持久化→装载→模型开关→配额；配额消耗在供应商校验
        之前的原始时序不变）。

        enabled/max_depth 的创建闸在 `run_subagent` 入口先行判定（早于本段
        ），因此本段不重复检查、也不消耗配额。
        """
        cfg = self.resolve(subagent_type)
        if cfg is None:
            # D05（2026-10-09）：原文案把两种成因并列（「未知子代理类型**或**未配置
            # [agents]」）——当 `[agents]` 其实配了、只是类型名写错时，会把人引去改配置。
            # 现按成因区分：有可用类型 ⇒ **列出清单**（模型可直接改对）；一个都没有 ⇒
            # 才提示检查配置。
            _avail = sorted(self.list_types())
            if _avail:
                _msg = (f"未知子代理类型 {subagent_type!r}——可用: {', '.join(_avail)}"
                        f"（缺省 = 第一个配置）")
            else:
                _msg = ("未配置任何子代理类型——请检查 [agents] 与 agents/ 预设目录"
                        "（deeparche.toml）")
            raise _SubagentDeny(SubAgentResult(
                status="error", output=_msg, subagent_id="", depth=0,
            ))
        # 持久化判定（工具参数显式 > 类型声明；persistent 默认 true，
        # 显式 persistent=false 表示一次性——不建会话/不入名单）
        if persistent is None:
            do_persist = bool(cfg.persistent)
        else:
            do_persist = bool(persistent)
        if persistent and not cfg.persistent:
            # T8（2026-10-06 F9）：被拒 ⇒ 提示里带**可直接粘贴**的配置片段
            self._raise_deny(
                "denied",
                (f"子代理类型 {cfg.name} 未开启持久化（persistent=false）——"
                 f"模型请求 persistent=true 被拒绝。可在 [agents.{cfg.name}] "
                 f"或 agents/{cfg.name}/agent.toml 的 [agent] 节开启。\n"
                 + render_config_snippet(
                     f"agents.{cfg.name}", {"persistent": True})))
        # 名单条目与“会话落盘”解耦：请求持久化（非显式 persistent=false）
        # 即进入当前名单（即使装配缺 session_mgr 而降级为无状态）。
        roster_record = bool(do_persist)
        if do_persist and self._deps.session_mgr is None:
            if persistent:
                # 模型**显式**申请持久化、而装配不支持 ⇒ 拒绝（可感知——申请模式）
                self._raise_deny(
                    "denied",
                    "子代理持久化不可用（装配未提供会话管理器）——"
                    "persistent=true 被拒绝。")
            # 仅**类型默认**要求持久化、而装配不支持 ⇒ **降级为无状态**（不阻断）
            # + 可见告警（2026-10-19 用户裁定）：`persistent` 默认 true 后，任何
            # 未注入 session_mgr 的装配（服务面/嵌入方/平台-only）都会走到这里；
            # 默认值不得**拒绝请求**——能力缺失应降级并可见（对齐"默认开放"原则）
            warnings.warn(
                f"子代理类型 {cfg.name!r} 声明 persistent=true，但装配未提供会话"
                "管理器 ⇒ 本次**降级为无状态**（不落盘、不可续接）。"
                "如需持久化请由装配方注入 session_mgr。",
                RuntimeWarning, stacklevel=2)
            do_persist = False

        loaded, messages_log = self._load_resumable_state(
            subagent_id, do_persist, fresh_id)

        # 模型选择权限校验（申请模式——统一开关语义）
        if (model is not None or thinking_effort is not None) \
                and not self._policy.allow_model_change:
            self._raise_deny("denied",
                             "已拒绝：模型更换未开启——需要配置 [subagent] "
                             "allow_model_change=true（供应商/模型/思考强度选择权限"
                             "由用户决定——请向用户申请开启后重试）\n"
                             + render_config_snippet(
                                 "subagent", {"allow_model_change": True}))

        # 配额校验（软失败语义——对齐 Kilo 权限 deny；顺序：quota→active 锁）
        # max_total 以当前名单/状态 total_calls 为唯一源（阶段2产品持久化）。
        with self._quota_lock:
            with self._roster_lock:
                _rdata = self._load_roster()
                _total = int(_rdata.get("total_calls") or 0)
                if self._policy.max_total > 0 and _total >= self._policy.max_total:
                    self._raise_deny(
                        "denied",
                        f"subagent 调用已达会话上限（max_total={self._policy.max_total}）")
                with self._active_lock:
                    active_count = len(self._active)
                if self._policy.max_concurrent > 0 and active_count >= self._policy.max_concurrent:
                    self._raise_deny(
                        "denied",
                        f"subagent 并发已达上限（max_concurrent={self._policy.max_concurrent}）")
                # 既有 persistent 目标续接：配额/并发闸通过后、total_calls
                # 递增与名单保存前，用本次子 owner 作原子占用判定（tmp
                # owner 不可直接 resume 正在运行的同会话）。
                if owner_id and loaded is not None and subagent_id:
                    _mgr = self._deps.session_mgr
                    _acquire = getattr(_mgr, "acquire_writer", None)
                    if callable(_acquire):
                        try:
                            _acquire(subagent_id, owner_id)
                        except SessionBusy as exc:
                            self._raise_deny("error", f"错误: {exc}")
                        except Exception as exc:                # noqa: BLE001
                            self._raise_deny("error", f"错误: {exc}")
                        if claim_box is not None:
                            claim_box["sid"] = subagent_id
                # id 分派（续接沿用 / 显式保留 / 持久随机预留 / 非持久随机）：
                # 放在配额/并发闸之后、名单 total_calls 写入之前——reserve
                # 耗尽/缺接口 fail-visible 且不留名单脏数据；配额拒绝零消耗。
                if not subagent_id:
                    subagent_id = self._allocate_subagent_id(
                        subagent_id, loaded, do_persist)
                _rdata["total_calls"] = _total + 1
                self._save_roster(_rdata)
        return cfg, do_persist, roster_record, loaded, messages_log, subagent_id

    @property
    def allow_model_change(self) -> bool:
        """模型选择全局开关（2026-08-19 P3'——展示层（main.py）注册 model_info
        工具/生成描述文案时读取——duck-typing 契约）。"""
        return self._policy.allow_model_change

    @property
    def inject_messages(self) -> dict | None:
        """用户通道**注入文案表**（D2 2026-10-16——duck-typing 契约）。

        展示层（`product/orch/app.py::register_subagent_tool`）注册 subagent 工具
        时读取：该工具的后台占位文案（键 `subagent_background_started`）出自本表。
        **为什么不改 `subagent_tool_register` 回调签名**：那个回调是**对外契约**
        （`AssemblyConfig.subagent_tool_register`，第三方 harness / 示例 / 测试
        各自实现，签名 `(registry, subagent_mgr) -> None`）——加参数会连带改
        6+ 处实现；而本表**已经**随 policy 进了 manager（同一张生效表），
        经本属性读取与既有 `allow_model_change` **完全同构**（同一读取面、
        同一容器），且不产生第二条配置读取路径（真源仍是装配期解析的
        `AssemblyConfig.inject_messages`）。
        """
        return self._policy.inject_messages

    @property
    def total_calls(self) -> int:
        """已消耗总调用数（名单状态 total_calls 单源；含失败/取消——不回收）。"""
        with self._roster_lock:
            return int(self._load_roster().get("total_calls") or 0)

    def list_types(self) -> list[str]:
        """可用子代理类型名列表（2026-08-03——模型可见清单：subagent 工具
        描述动态生成——模型无需阅读 toml 即可知道可选 subagent_type）。"""
        return sorted(self._policy.configs)


class SubAgentFactory:
    def __init__(self, manager):
        self._manager = manager

    def __getattr__(self, name):
        if name == "_manager":
            raise AttributeError(name)
        manager = object.__getattribute__(self, "_manager")
        try:
            return object.__getattribute__(manager, name)
        except AttributeError:
            return manager.__getattr__(name)

    def __setattr__(self, name, value):
        if name == "_manager":
            object.__setattr__(self, name, value)
        else:
            setattr(object.__getattribute__(self, "_manager"), name, value)

    def _phase_prepare_llm(self, cfg, provider, model, thinking_effort,
                           subagent_id: str | None = None):
        """③ llm 连接继承 + provider/model 双轨解析 + 档位校验 +
        override 应用（原 729-823 逐字搬移）。"""
        llm = self._deps.llm_factory() if self._deps.llm_factory else self._parent_loop().llm
        _pa = getattr(llm, "adapter", None)
        _parsed_spec, _parsed_model = self._parse_model_selection(provider, model)
        reject = self._reject_single_model_mismatch(model)
        if reject is not None:
            raise _SubagentDeny(reject)
        # T3（2026-10-05）：provider/model 白黑名单——**插在既有优先级链
        # 末尾**（工具 provider+model > 继承父）；无显式选择（继承父）
        # ⇒ 免检。未配名单 ⇒ 本检查零行为变化。
        _reject_model = self._check_model_allowed_for(
            provider, model, cfg, _parsed_spec, _parsed_model)
        if _reject_model is not None:
            self._raise_deny("denied", _reject_model)
        # 档位校验（目标模型——拒绝+提示重选——非降级——避免不可控）
        _eff_reject = self._validate_effort(
            self._resolve_target_model(model, cfg, provider), thinking_effort,
            spec=_parsed_spec or self._deps.active_spec)
        if _eff_reject is not None:
            self._raise_deny("denied", _eff_reject)
        llm = self._apply_model_override(
            llm, _pa, model, cfg, thinking_effort,
            _parsed_spec, _parsed_model, provider,
            child_session_id=subagent_id)
        # H1：无模型覆盖路径重绑子代理渲染上下文（{session_id}=自身 id）
        llm = self._bind_child_headers(llm, _pa, subagent_id)
        return llm, _parsed_spec, _parsed_model

    def _child_prompts(self, cfg: SubAgentConfig) -> dict:
        """子实例生效 `[prompts]`（D25：未提供 → 全局；提供 → **整表覆盖**）。

        不做 key merge：类型级 `[prompts]` 即完整生效表（缺失键走内置默认）；
        loop_messages 随整表。作用域：该智能体自身调用——新 dict，父会话零改写。
        """
        if cfg.prompts is not None:
            return dict(cfg.prompts)
        return dict(self._policy.global_prompts or {})

    def _phase_build_child(self, cfg, llm, hooks_flag,
                           _parsed_spec, _parsed_model,
                           max_turns: int | None = None,
                           only_tools: tuple[str, ...] | None = None,
                           exclude_tools: tuple[str, ...] = (),
                           subagent_id: str = "", restore=None,
                           persist: bool = False,
                           writer_owner: str | None = None) -> "ChildBuild":
        """④ 构造装配负载 → 委托 SessionAssembler（P3 2A）。

        本方法只做策略解析（生效 prompts / 模型能力 / 定价 / 审批包装 /
        轮次）；Context/Loop/Tools/Tracker/Runner/agent loader 的机械装配
        全部由 `SubAgentDeps.assembler`（唯一实现 ProductSessionAssembler）
        完成。缺失 assembler ⇒ fail-visible，禁止手工装配回退（裁决 C）。
        """
        assembler = self._deps.assembler
        if assembler is None:
            raise ValueError(
                "子代理装配器缺失：SubAgentDeps.assembler 必填"
                "（唯一实现 ProductSessionAssembler；禁止手工装配回退）")

        # 生效 prompts / model_calls（prompts 整表；model_calls section 级：
        # 类型出现的 section 整体替换全局，未出现的继承全局）
        _prompts = self._child_prompts(cfg)
        _model_calls = merge_model_call_sections(
            self._policy.global_model_calls, cfg.model_calls)
        cfg_eff = _dc_replace(
            cfg, prompts=_prompts, model_calls=_model_calls)

        # capabilities / pricing 由**实际使用的模型/供应商**解析（覆盖后 adapter）
        effective_spec = _parsed_spec or self._deps.active_spec
        _rmodel = getattr(getattr(llm, "adapter", None), "model", None)
        _rcfg = self._model_cfg(_rmodel, spec=effective_spec)
        _pcap = getattr(self._parent_loop(), "capabilities", None) or {}
        from deeparche.core.media import media_capabilities
        sub_caps = media_capabilities(
            _rcfg,
            media_exts=_pcap.get("media_exts") if "media_exts" in _pcap else None)

        _pricing = None
        from deeparche.orch.providers import pricing_for
        if _parsed_spec is not None:
            _pricing = pricing_for(_parsed_spec, _parsed_model or "",
                                   self._deps.cost_presets)
        elif self._deps.active_spec is not None and _rmodel:
            _pricing = pricing_for(self._deps.active_spec, _rmodel,
                                   self._deps.cost_presets)
        _owner = self._parent_session_id()
        root_sid = self._root_session_id()
        lineage = tuple(self._deps.lineage or ())
        if _owner and (not lineage or lineage[-1] != _owner):
            lineage = (*lineage, _owner)

        # P-A：先建 late-bound provider——子 scoped builder 用它注册管理族
        # （builtin:subagent 包）；bundle 完成后再构造嵌套 manager 并 bind。
        manager_ref = SubAgentManagerRef(self._policy)
        _writer_owner = (str(writer_owner or "").strip()
                         or f"child-{uuid.uuid4().hex}")
        payload = SubAgentAssemblyPayload(
            cfg=cfg, cfg_eff=cfg_eff, prompts=_prompts,
            policy=self._policy, deps=self._deps, llm=llm,
            parsed_spec=_parsed_spec, parsed_model=_parsed_model,
            effective_spec=effective_spec,
            capabilities=sub_caps, pricing=_pricing,
            max_turns=max_turns,
            safety_checker=self._build_child_checker(),
            only_tools=only_tools, exclude_tools=tuple(exclude_tools or ()),
            subagent_manager=manager_ref,
            hooks_enabled=hooks_flag, persist=persist, restore=restore,
            writer_owner=_writer_owner,
        )
        bundle = assembler.build(SessionSpec(
            session_kind="subagent", session_id=subagent_id,
            parent_session_id=_owner,
            root_session_id=root_sid, lineage=lineage,
            payload=payload, parent_scope=self._deps.scope,
        ))

        # 嵌套 manager：编排图留 orch（方案 A）。子代理能力不再由父授予——
        # 每个 child 都有**自己的** manager（工具面是否出现由 child effective
        # [tools.policy] 决定；调用深度由自身 policy.max_depth 决定）。
        # P3 2C（D1/D2/D3）：嵌套 manager 以**本子实例**为父身份——
        # parent=本子 sid、root 恒定、lineage=本子祖先链；prompts 以本
        # 子实例生效表为全局基线；active_spec=本子实际 provider。
        sub_manager = SubAgentManager(
            _dc_replace(
                self._deps,
                parent_loop=bundle.loop,
                parent_loop_getter=None,
                session_id_getter=None,
                root_session_id_getter=None,
                state_getter=None,
                parent_registry=bundle.tools,
                background_runner=bundle.runner,
                scope=bundle.scope,
                llm_factory=None,
                session_id=subagent_id,
                parent_session_id=subagent_id,
                root_session_id=root_sid,
                lineage=tuple(lineage),
                active_spec=effective_spec,
                # S3：整棵树共享 root broker（父只 forward）
                approval_broker=self._approval_broker,
            ),
            _dc_replace(
                self._policy, depth=self._policy.depth + 1,
                global_prompts=dict(payload.prompts),
                global_model_calls=(payload.cfg_eff.model_calls
                                    if payload.cfg_eff.model_calls
                                    is not None
                                    else self._policy.global_model_calls),
                global_title_prompt=(payload.prompts.get("title_prompt")
                                     or self._policy.global_title_prompt),
            ),
        )
        manager_ref.bind(sub_manager)
        if bundle.scope is not None:
            # S3 TreeScope：子 scope 关闭时递归 close 自己的子树（幂等）。
            bundle.scope.own(
                "subagent_mgr", sub_manager,
                closer=lambda m: getattr(m, "close_all", lambda: 0)())

        return ChildBuild(
            system=bundle.system, context=bundle.context, loop=bundle.loop,
            runner=bundle.runner, manager=sub_manager, tracker=bundle.tracker,
            tools=bundle.tools, event_journal=bundle.event_journal,
            scope=bundle.scope)

    def _build_child_tools(self, cfg: SubAgentConfig,
                           only_tools: tuple[str, ...] | None = None,
                           exclude_tools: tuple[str, ...] = (), *,
                           policy: Any = None,
                           session_id: str = "",
                           context: Any = None) -> ToolRegistry:
        """构建子工具集（薄封装——实现单源 `build_child_tools`）。

        诊断/测试入口没有真实 child loop，因此只提供 **未绑定** 的 late-bound
        provider：包/命令面可见，执行管理工具会 fail-visible（真实子实例
        一律经 `_phase_build_child` 绑定自己的 manager）。
        """
        return build_child_tools(
            self._deps, cfg, only_tools, exclude_tools, policy=policy,
            session_id=session_id, context=context,
            subagent_manager=SubAgentManagerRef(self._policy))

    def _new_subagent_id(self) -> str:
        """生成唯一子代理标识（与持久共用 `sub-<12hex>` 随机生成器）。"""
        return new_session_id(prefix="sub-")


#: build_child_tools 附加在子 scoped registry 上的最终工具策略属性。
#: 运行期包（MCP 等）在 scoped 构建之后物化时，沿用同一份 effective policy
#: 做工具级视图过滤（不是第二来源——命令层与静态工具仍由 builder 单源构建）。
CHILD_TOOL_POLICY_ATTR = "_dach_child_tool_policy"


def attach_child_tool_policy(registry: Any, policy: Any) -> Any:
    """把最终子代理工具策略附加到 scoped registry（运行期包过滤用）。"""
    try:
        setattr(registry, CHILD_TOOL_POLICY_ATTR, policy)
    except Exception:                                       # noqa: BLE001
        pass
    return registry


def child_tool_policy(registry: Any) -> Any:
    """读取 build_child_tools 附加的最终工具策略（无附加 = None）。"""
    return getattr(registry, CHILD_TOOL_POLICY_ATTR, None)


def _policy_supports_merge(policy: Any) -> bool:
    """策略对象能否安全派生（dict / 六字段 dataclass）。"""
    return (isinstance(policy, dict)
            or (is_dataclass(policy)
                and hasattr(policy, "only_tools")
                and hasattr(policy, "exclude_tools")))


def _merge_child_tool_policy(
        policy: Any,
        only_tools: tuple[str, ...] | None,
        exclude_tools: tuple[str, ...],
) -> Any:
    """把 invocation 并入 child effective policy（仅工具级）。

    - only：与自身 only 取交集（缺省=全部；[]=空集）；
    - exclude：并集（exclude 胜出）；
    - 不新增能力（invocation 只能收紧）；
    - 返回与入参同形的策略（dict / frozen dataclass），供 builder 一次性过滤。
      None / 非六字段对象原样返回（调用方按需做视图兜底）。
    """
    if policy is None:
        return None
    inv_only = set(only_tools) if only_tools is not None else None
    inv_exclude = tuple(dict.fromkeys(tuple(exclude_tools or ())))
    if isinstance(policy, dict):
        only = policy.get("only_tools")
        if inv_only is not None:
            only = (sorted(set(only) & inv_only)
                    if only is not None else sorted(inv_only))
        excl = tuple(dict.fromkeys(
            (*(policy.get("exclude_tools") or ()), *inv_exclude)))
        merged = dict(policy)
        merged["only_tools"] = None if only is None else list(only)
        merged["exclude_tools"] = list(excl)
        return merged
    if _policy_supports_merge(policy):
        only = getattr(policy, "only_tools", None)
        if inv_only is not None:
            only = (tuple(sorted(set(only) & inv_only))
                    if only is not None else tuple(sorted(inv_only)))
        excl = tuple(dict.fromkeys(
            (*(getattr(policy, "exclude_tools", ()) or ()), *inv_exclude)))
        return _dc_replace(
            policy, only_tools=only, exclude_tools=excl)
    return policy


def _apply_invocation_view(
        registry: Any,
        only_tools: tuple[str, ...] | None,
        exclude_tools: tuple[str, ...],
) -> None:
    """视图兜底：无可用策略对象时只清工具、保留命令（不 clone）。"""
    names = set(getattr(registry, "names", ()) or ())
    allowed = set(names)
    if only_tools is not None:
        allowed &= set(only_tools)
    allowed -= set(exclude_tools or ())
    for name in names:
        if name not in allowed:
            registry.unregister(name)


def build_child_tools(deps: SubAgentDeps, cfg: SubAgentConfig,
                      only_tools: tuple[str, ...] | None = None,
                      exclude_tools: tuple[str, ...] = (), *,
                      policy: Any = None,
                      session_id: str = "",
                      context: Any = None,
                      subagent_manager: Any = None) -> ToolRegistry:
    """构建子工具集——**能力来自子代理自身 effective config**（0.50.0 Phase 4）。

    规则（I6/I7——DEC-000097/100；I2/I3 S2）：
    - **能力底 = 定义池**（`deps.definition_pool`；嵌套层继承根定义池），
      不是父代理当前视图。产品装配在此定义池上按子实例身份重注册产品工具面
      （`deps.child_tools_assembler` —— 同名覆盖，会话状态归子会话），再经
      `capability_scope_builder` 按 global + 类型 `tool_policy` 构建 scoped。
      未注入 scope builder（只用内核 / 第三方 harness）⇒ 以定义池为源做
      `clone` 视图过滤。
    - **invocation 只做本次视图收窄**：`only_tools`（缺省=不收窄；[]=空集）
      / `exclude_tools`（缺省/[]=不排除；exclude 胜出）；不存储、不跨 resume、
      不改运行期；只允许工具级。
    - **命令不随工具级过滤**：invocation 只进工具视图（最终 policy 的
      only/exclude），builder 构建后的命令层完整保留；fallback（无 scope
      builder）也必须保留定义池命令。
    - **管理族 = builtin:subagent 普通包**：不再 hard_exclude；由 scope
      builder 在包注册面按包级准入注册（late-bound `subagent_manager`
      provider 供执行时解析当前 child manager）。
    """
    spec_policy = policy if policy is not None else getattr(
        cfg, "tool_policy", None)
    only, deny = _policy_tool_sets(spec_policy)
    base = getattr(deps, "definition_pool", None)
    if base is None:
        # 第三方/内核调用无定义池注入：唯一可用来源是传入的 registry。
        base = deps.parent_registry
    assembler = deps.child_tools_assembler
    if assembler is not None:
        # 子实例产品工具面：在**定义池**上重注册（不是父视图的过滤结果）。
        # 注意：clone 只复制工具、不复制命令 ⇒ 命令必须从定义池补回，
        # 否则 fallback 与 scoped builder 都会看到空命令层。
        source = base.clone()
        _tmp = ToolRegistry()
        assembler(_tmp, session_id=session_id, context=context)
        _snap = source.snapshot()
        _tmp_snap = _tmp.snapshot()
        _snap["tools"].update(_tmp_snap["tools"])
        _snap["commands"] = dict(base.snapshot()["commands"])
        _snap["commands"].update(_tmp_snap["commands"])
        source.restore(_snap)
    else:
        source = base
    if only is not None or deny:
        _warn_unknown_child_policy(
            only, deny, source, name=getattr(cfg, "name", ""))
    final_policy = _merge_child_tool_policy(
        spec_policy, only_tools, exclude_tools)
    scope_builder = getattr(deps, "capability_scope_builder", None)
    if callable(scope_builder):
        # 0.50.0 Phase 3/4：子实例 scoped registry 由统一 builder 构建
        # （包级准入 + 命令层 + 子代理自身 effective policy；invocation
        # 已并入同一 policy，不再在 builder 之后 clone 裁剪）。
        # P-A：late-bound manager provider 只作包注册面输入（执行时解析）。
        # 契约唯一：builder 必须接收 keyword-only `subagent_manager`。
        # 旧三参 builder 在此 TypeError fail-visible——不得静默退化为
        # “不物化管理族”的第二行为（I4/I5：0 兼容、单一注册面）。
        scoped = scope_builder(
            cfg, final_policy, source, subagent_manager=subagent_manager)
        if not _policy_supports_merge(spec_policy):
            # 无可用策略对象（第三方 builder / 未注入 policy）：只做视图
            # 兜底（工具）——命令层保持完整。
            _apply_invocation_view(
                scoped, only_tools, exclude_tools)
        if only_tools is not None or exclude_tools:
            _warn_unknown_child_policy(
                tuple(only_tools or ()), tuple(exclude_tools or ()),
                scoped, name=getattr(cfg, "name", ""))
        return attach_child_tool_policy(
            scoped,
            final_policy if _policy_supports_merge(final_policy) else None)
    # 无 scope builder 的 fallback：工具级过滤后**补回命令**（0.49 clone
    # 命令为空，不得裸裁后直接返回）。
    only_final, deny_final = _policy_tool_sets(final_policy)
    allow: set[str] | None = (
        None if only_final is None else set(only_final))
    if only_tools is not None:
        allow = (set(only_tools) if allow is None
                 else allow & set(only_tools))
    deny_all = set(deny_final) | set(exclude_tools or ())
    registry = source.clone(allow=allow, deny=deny_all or None)
    _snap = registry.snapshot()
    _snap["commands"] = source.snapshot()["commands"]
    registry.restore(_snap)
    if only_tools is not None or exclude_tools:
        _warn_unknown_child_policy(
            tuple(only_tools or ()), tuple(exclude_tools or ()),
            registry, name=getattr(cfg, "name", ""))
    return attach_child_tool_policy(
        registry,
        final_policy if _policy_supports_merge(final_policy) else None)


def _policy_tool_sets(policy: Any) -> tuple[tuple[str, ...] | None,
                                            tuple[str, ...]]:
    """读取 only_tools/exclude_tools（PolicySpec 或六字段原始表）。"""
    if policy is None:
        return None, ()
    if isinstance(policy, dict):
        only = policy.get("only_tools")
        exclude = policy.get("exclude_tools") or ()
    else:
        only = getattr(policy, "only_tools", None)
        exclude = getattr(policy, "exclude_tools", ()) or ()
    only_t = tuple(str(x) for x in only) if only is not None else None
    return only_t, tuple(str(x) for x in exclude)


def _warn_unknown_child_policy(only: tuple[str, ...] | None,
                               exclude: tuple[str, ...],
                               registry: Any, *, name: str) -> None:
    names = set(getattr(registry, "names", ()) or ())
    missing = sorted((set(only or ()) | set(exclude)) - names)
    if missing:
        warnings.warn(
            f"[工具] 子代理 {name!r} 的 [tools.policy] 引用未注册工具: "
            f"{', '.join(missing)}——已从工具视图剔除",
            RuntimeWarning, stacklevel=3)


class SubAgentDriver:
    def __init__(self, manager):
        self._manager = manager

    def __getattr__(self, name):
        if name == "_manager":
            raise AttributeError(name)
        manager = object.__getattribute__(self, "_manager")
        try:
            return object.__getattribute__(manager, name)
        except AttributeError:
            return manager.__getattr__(name)

    def __setattr__(self, name, value):
        if name == "_manager":
            object.__setattr__(self, name, value)
        else:
            setattr(object.__getattribute__(self, "_manager"), name, value)

    def _drain_steers(self, subagent_id: str, sub_loop: Any) -> None:
        """把待投递插话写入子代理上下文（T5——**子代理线程** = 串行点）。

        `steer_background`（调用方线程）只入队；本方法在 `_drive` 的事件
        循环里出队并 `context.inject` ⇒ 与 `build_messages` 同线程，
        **一次性通知已是 NoticeEvent**，append/投影串行。
        """
        with self._active_lock:
            pend = self._steer_pending.get(subagent_id)
            if not pend:
                return
            items = list(pend)
            pend.clear()
        self._roster_sync_steer_pending(subagent_id, [])
        ctx = getattr(sub_loop, "context", None)
        if ctx is None:
            return
        for m in items:
            try:
                ctx.inject(m)
            except Exception:  # noqa: BLE001 —— 注入失败不阻断子代理
                pass

    def _drive_snapshot(self, sub_loop: Any, start_turn: int = 0) -> str:
        """取消残值**只读导出**（T4 2026-10-05；E1 收窄作用域）。

        T0 定论（不要重新发明）：`_DriveState` 是 `_drive` 的**局部变量**
        ⇒ `cancel_background` 取不到；改从 `sub_loop.context.turns` 导出
        （Q1 已证 `_save_cancelled_partial` 已把本轮残值入库）。**只读——
        不修改任何状态**（顺序硬约束：调用方须**先取残值、再置取消标记**）。

        E1（2026-10-05）：只导出**本次任务追加**的轮次（`start_turn` 起）——
        续接（`persistent`）会话的历史不得被当成本次"部分产出"；`start_turn`
        按当前长度 **clamp**（compaction 会替换 turns，索引可能越界）。
        """
        try:
            _ctx = getattr(sub_loop, "context", None)
            turns = list(getattr(_ctx, "turns", ()) or ())
        except Exception:  # noqa: BLE001 —— 取残值失败不得阻断取消
            return ""
        try:
            _s = max(0, min(int(start_turn or 0), len(turns)))
        except (TypeError, ValueError):
            _s = 0
        parts: list[str] = []
        for t in turns[_s:]:
            if str(getattr(t, "role", "")) != "assistant":
                continue
            for p in (getattr(t, "parts", ()) or ()):
                if str(getattr(p, "type", "")) == "text":
                    _txt = getattr(p, "text", None)
                    if _txt:
                        parts.append(str(_txt))
        return "\n".join(x for x in parts if x).strip()

    def _drive(
        self,
        subagent_id: str,
        task: str,
        confirm_handler: Callable[[Any], str] | None,
        allow_pending: bool = False,
        msgs: list[dict] | None = None,
    ) -> SubAgentResult:
        """驱动子代理生成器并收集结果。

        R4-3（2026-09-19）：阶段方法拆分（**纯搬移——行为逐字节保持**）——
        本方法=编排器（事件分派）；阶段：
          `_drive_handle_confirm`（审批三路 + resolve_confirm）
          `_drive_handle_tool_call`（轮叙述收尾 + 工具调用/消息收集）
          `_drive_handle_done`（轮级收尾 + usage 快照）
          `_drive_finalize`（输出组装 + 终稿落盘 + 返回 SubAgentResult）
        收集状态 = `_DriveState`（字段语义与原局部变量一一对应）。

        关键（设计文档 7.1 事实 2）：confirm_request yield 后生成器挂起，
        必须消费并 resolve_confirm 才能恢复——否则死锁。

        审批决策三路（2026-08-03）：
        - confirm_handler 提供 → 调用（同步回调）
        - allow_pending（异步模式）→ 注册待决审批阻塞（父主线程 tick 弹窗）
        - 否则 → 默认拒绝（同步模式——父主线程阻塞，弹窗无处执行）

        Args:
            subagent_id: 子代理标识
            task: 子任务（run_stream 会 add_user 到子上下文）
            confirm_handler: confirm_request 决策回调（None = 默认拒绝）
            allow_pending: 允许审批事件通道（True = 无 handler 时走 pending）

        Returns:
            SubAgentResult；usage 结构化回传 + 子代理独立记账
        """
        sub_loop = self._active[subagent_id]["loop"]
        # 2026-08-16（有状态子代理）：消息收集——持久化落盘源（SessionLog——
        # 主代理同一实现；R4-3：状态入 _DriveState）
        from deeparche.orch.log import SessionLog
        # T2（2026-10-04）：后台任务进度对象（sid 键；同步调用无对象 → None
        # ——零开销、零行为变化）
        _prog = self._bg_progress.get(subagent_id)
        st = _DriveState(msg_log=SessionLog(msgs), progress=_prog)
        if _prog is not None:
            _prog.mark("running")
            self._roster_on_progress(subagent_id, _prog.snapshot())
        # E1（2026-10-05）：记录**本次任务起点**轮索引——残值只导出本次追加
        # 的轮次（续接会话的历史不得被当成本次"部分产出"）；compaction 会
        # 替换 turns ⇒ 消费侧 clamp。
        try:
            _start_turn = len(getattr(sub_loop.context, "turns", ()) or ())
        except Exception:  # noqa: BLE001 —— 计数失败按 0（旧行为）
            _start_turn = 0
        # T1（2026-12-10）：子会话成本条目同样绑定真实 assistant 事件——
        # 记录任务起点坐标与既有 ledger 长度，结束后只绑定本次新建 turn。
        try:
            _start_seq = (int(sub_loop.context.events[-1].seq)
                          if getattr(sub_loop.context, "events", None) else 0)
        except Exception:  # noqa: BLE001
            _start_seq = 0
        _tracker = self._active.get(subagent_id, {}).get("tracker")
        _cost_turns_before = len(
            getattr(_tracker, "structured_turns", ()) or ())
        # PLAN-000500 G1：子代理 turn 的 start 快照必须在 run_stream（文件
        # 变更）之前捕获；缺失时本轮在持久化侧记为 gap（可见降级）。
        _snap_cp = (self._active.get(subagent_id) or {}).get(
            "snapshot_checkpoint")
        if (self._deps.snapshot_begin is not None
                and isinstance(_snap_cp, dict)):
            try:
                self._deps.snapshot_begin(_snap_cp, _start_seq)
            except Exception as exc:                # noqa: BLE001
                import warnings
                warnings.warn(
                    f"子代理轮次开始快照失败（本轮记为 gap）: {exc}",
                    RuntimeWarning, stacklevel=2)
        with self._active_lock:
            _info = self._active.get(subagent_id)
            if _info is not None:
                _info["task_start_turn"] = _start_turn
        # OUT-000251：父回合取消传播到子代理（token 树；不新增取消通道）
        _parent_token = getattr(self._parent_loop(), "turn_token", None)
        if _parent_token is not None:
            sub_loop.bind_parent_turn_token(_parent_token)
        # T2（REPORT-001058 2.3）：进入驱动前确定预取消（_cancelled_sids 或
        # 取消 token）；预取消可直接 retiring（不要求先发 running）。
        try:
            _loop_cred = getattr(sub_loop, "is_cancelled", False)
            _loop_cancelled = bool(
                _loop_cred() if callable(_loop_cred) else _loop_cred)
        except Exception:                           # noqa: BLE001
            _loop_cancelled = False
        with self._active_lock:
            _pre_cancelled = (subagent_id in self._cancelled_sids
                              or _loop_cancelled)
        if _pre_cancelled:
            self._publish_child_turn_status(
                subagent_id, "retiring", {"cancelling": True})
            try:
                sub_loop.cancel()
            except Exception:                       # noqa: BLE001
                pass
        else:
            self._publish_child_turn_status(
                subagent_id, "running", {"source": "subagent"})
            # 并发取消落在检查与发布之间：已取消则不再启动新回合（fresh
            # token 不继承旧 token 取消；_cancelled_sids 是预取消凭据）。
            with self._active_lock:
                _late_pre = subagent_id in self._cancelled_sids
            if _late_pre:
                _pre_cancelled = True
                self._publish_child_turn_status(
                    subagent_id, "retiring", {"cancelling": True})
                try:
                    sub_loop.cancel()
                except Exception:                   # noqa: BLE001
                    pass
        _events = iter(()) if _pre_cancelled else sub_loop.run_stream(task)
        try:
            for ev in _events:
                # T5：投递待发插话（**本线程**调 context.inject ⇒ 与
                # build_messages 同线程串行——无竞态）
                self._drain_steers(subagent_id, sub_loop)
                self._publish_child_stream_event(subagent_id, ev)
                if ev.type == "confirm_request":
                    self._drive_handle_confirm(
                        sub_loop, subagent_id, ev, confirm_handler,
                        allow_pending, st)
                elif ev.type == "tool_call":
                    self._drive_handle_tool_call(st, ev)
                elif ev.type == "tool_result":
                    # 消息收集：工具结果条目（顺序契约：tool_calls 条目已在
                    # tool_call 事件处落——结果配对——与主代理同构）
                    st.msg_log.append_tool_result(
                        getattr(ev, "tool_call_id", "") or "",
                        getattr(ev, "tool_name", "") or "",
                        getattr(ev, "tool_result", "") or "",
                        error_code=getattr(ev, "error_code", "") or "")
                elif ev.type == "tool_result_rewrite":
                    # 崩溃回收（2026-09-14）：未送达工具结果被内核改写为失败
                    # 说明——同步子代理日志（上下文与落盘一致）
                    st.msg_log.rewrite_tool_result(
                        getattr(ev, "tool_call_id", "") or "",
                        getattr(ev, "delta", "") or "",
                        error_code="result_reclaimed")
                elif ev.type == "text":
                    st.current_parts.append(ev.delta or "")
                elif ev.type == "error":
                    st.status = "error"
                    st.outputs.append(ev.delta or "")
                elif ev.type == "usage":
                    # T2 修正（P1-1）：内核**逐步透传**的单源信号
                    # （core/loop.py:695——每次 LLM 调用恰一次、值为该次
                    # **增量**）⇒ 轮次 +1 + 累加 token（运行中即可见）
                    if st.progress is not None:
                        st.progress.note_turn(getattr(ev, "usage", None))
                        self._roster_on_progress(subagent_id, st.progress.snapshot())
                elif ev.type == "done":
                    self._drive_handle_done(st, ev)
        except Exception as exc:
            st.status = "error"
            st.outputs.append(f"子代理执行异常: {exc}")
        # S3：取消凭据（token 唯一读入口）——run_stream 消费结束/异常处理后
        # 读取子 loop.is_cancelled；真实取消置 cancelled，provider error/
        # HookAbortRun 等 abort 保持 error/既有状态。
        # 注意：TurnTransaction.fail 与 cancel 对称传播 token.cancel
        # （reason=llm_error/aborted...），故 token.cancelled 为真时还须看
        # 回合终态是否为 failed——failed=abort（非用户取消），保持既有错误。
        try:
            _cancel_cred = getattr(sub_loop, "is_cancelled", False)
            _is_cancelled = bool(
                _cancel_cred() if callable(_cancel_cred) else _cancel_cred)
        except Exception:  # noqa: BLE001 —— 凭据不可读按未取消
            _is_cancelled = False
        _txn_failed = False
        if _is_cancelled:
            try:
                _turn_txn = getattr(sub_loop, "_turn_txn", None)
                _txn_failed = (
                    str(getattr(_turn_txn, "state", "") or "") == "failed")
            except Exception:  # noqa: BLE001 —— 终态不可读按未 failed
                _txn_failed = False
        if _is_cancelled and not _txn_failed:
            st.status = "cancelled"
        # PLAN-000500 坐标修正：轮次快照坐标 = 本轮任务 user 事件 seq
        # （不是回合末含控制事件的 seq），与 turn_targets/event fork 同坐标。
        _snap_seq = None
        try:
            for _ev in reversed(sub_loop.context.events):
                if int(_ev.seq) <= _start_seq:
                    break
                _turn = (_ev.payload.get("turn") or {}) \
                    if _ev.kind == "turn" else {}
                if _turn.get("role") == "user":
                    _snap_seq = int(_ev.seq)
                    break
        except Exception:  # noqa: BLE001 —— 坐标解析失败不阻断子代理
            _snap_seq = None
        if _snap_seq is not None:
            with self._active_lock:
                _snap_info = self._active.get(subagent_id)
                if isinstance(_snap_info, dict):
                    _snap_info["snapshot_seq"] = _snap_seq
        # T1：assistant 终止事件 durable 后绑定本次新建 TurnCost（只绑新记录）。
        _assistant_eid = None
        try:
            for _ev in reversed(sub_loop.context.events):
                if int(_ev.seq) <= _start_seq:
                    break
                _turn = (_ev.payload.get("turn") or {}) \
                    if _ev.kind == "turn" else {}
                if _turn.get("role") == "assistant":
                    _assistant_eid = _ev.event_id
                    break
        except Exception:  # noqa: BLE001 —— 绑定失败不阻断子代理结果
            _assistant_eid = None
        if _assistant_eid and _tracker is not None:
            _binder = getattr(_tracker, "bind_last_turn", None)
            if callable(_binder):
                _binder(_assistant_eid, created_after=_cost_turns_before)
        # T2（REPORT-001058 2.2/REPORT-001059）：settled 唯一发布点在 `_run`
        # 持久化/roster 终态确定后；此处不提前发布 settled。
        return self._drive_finalize(subagent_id, st)

    def _drive_handle_confirm(
        self,
        sub_loop: Any,
        subagent_id: str,
        ev: Any,
        confirm_handler: Callable[[Any], str] | None,
        allow_pending: bool,
        st: "_DriveState",
    ) -> None:
        """confirm_request 阶段（R4-3 2026-09-19 提取——行为保持）。

        审批决策（2026-08-19 阶段0——审批逐层上浮用户——用户定稿："遇到需要
        审批的逐层向上提交到用户交互进行审批"）。2026-08-26（最终精简）：
        决策经 resolve_confirm 三值回传（loop 事件协议——approve/deny/
        remember——remember 由子 loop 会话缓存处理——共享父 policy 的
        remember 语义）。三路：handler / allow_pending（上浮）/ 默认拒绝。
        """
        resolution = "deny"
        if confirm_handler is not None:
            decision = confirm_handler(ev)
            resolution = decision
        elif allow_pending:
            # 审批事件通道（恒上浮——同步执行也 pending——父主
            # 线程 wait_all tick 弹窗——递归可达嵌套层）
            decision = self._wait_approval(
                ev, subagent_id,
                self._active.get(subagent_id, {}).get("type", ""),
                loop=sub_loop)
            resolution = decision
            if decision == "timeout":
                # 超时兜底（2026-08-19 阶段0——无 tick 场景不
                # 死等）——工具按拒绝——可恢复（父代理重试即可）
                # T3-P1（2026-10-10）：保留 timeout 终态（不再降级为
                # denied）；工具结果仍走拒绝文案。
                if not getattr(sub_loop, "approval", None) and not getattr(
                        getattr(sub_loop, "context", None),
                        "approval_port", None):
                    self._audit_approval_timeout(ev)
                decision = "deny"
                if not st.sync_denied_notes:
                    # D2（2026-10-16）：文案可经 `[prompts].inject_messages` 覆盖
                    # （键集单源 core.inject_texts）；未配置 ⇒ 内置默认逐字节不变
                    st.sync_denied_notes.append(inject_text(
                        self._policy.inject_messages,
                        "subagent_approval_timeout",
                        "[子代理审批超时] 审批等待超时（父代理未处理"
                        "弹窗）——工具调用被拒绝。这是可恢复错误："
                        "父代理稍后重试即可。"))
        else:
            # 显式 allow_pending=False（防御语义——正常路径恒
            # True 不触达）：默认拒绝。优雅错误（2026-08-03 设计
            # 风格：有错误不掩盖——发现/记录/反馈/引导解决）
            decision = "deny"
            if not st.sync_denied_notes:
                # D2（2026-10-16）：同上——文案可覆盖（键 subagent_approval_unavailable）
                st.sync_denied_notes.append(inject_text(
                    self._policy.inject_messages,
                    "subagent_approval_unavailable",
                    "[子代理审批不可用] 子代理审批通道未开启，工具"
                    "调用被默认拒绝——审批未弹出（不是用户拒绝）。"
                    "这是可恢复错误：父代理改用 background=true "
                    "调用重试即可启用审批弹窗。"))
        sub_loop.resolve_confirm(resolution)

    def _drive_handle_tool_call(self, st: "_DriveState", ev: Any) -> None:
        """tool_call 阶段（R4-3 2026-09-19 提取——行为保持）。

        轮边界（2026-08-13 复审修正）：工具轮**无 done 事件**（loop 的 done
        只在无工具调用时产）——该轮叙述在 tool_call 处收尾（中间过程可见）；
        2026-09-14（落盘形状=实发）：本轮叙述先留存——随工具调用条目落盘
        （append_tool_call content），与主代理同构。
        """
        narrative = "".join(st.current_parts)
        if st.current_parts:
            st.outputs.append(narrative)
            st.current_parts = []
        # 记录实际工具调用（截断参数——防上下文膨胀；最多 10 条）
        if ev.tool_name and len(st.tool_calls) < 10:
            args = ev.tool_arguments or {}
            if not isinstance(args, str):
                args = str(args)
            st.tool_calls.append(f"{ev.tool_name}({args[:120]})")
        # T2：进度快照（当前动作 + 工具调用计数——**只写进度对象**，不碰
        # context/system/tools 字节）
        if st.progress is not None and ev.tool_name:
            _pa = ev.tool_arguments or {}
            st.progress.note_action(
                f"{ev.tool_name}({_pa if isinstance(_pa, str) else str(_pa)[:120]})")
            self._roster_on_progress(st.progress.subagent_id, st.progress.snapshot())
        # 消息收集：assistant 工具调用条目（SessionLog——与主
        # 代理同构——含 reasoning_content——续接 API 配对契约：
        # tool 消息必须前置 tool_calls——每调用一条目）。
        # 2026-09-14 修复：直接传 dict（与主路径
        # service/stream.py 同形）——SessionLog.append_tool_call
        # 内部单次 json.dumps；此前此处先 dumps 成字符串造成
        # 双重编码，持久子代理续接重放参数为字符串字面量。
        st.msg_log.append_tool_call(
            getattr(ev, "tool_call_id", "") or "",
            getattr(ev, "tool_name", "") or "",
            getattr(ev, "tool_arguments", None) or {},
            reasoning=getattr(ev, "reasoning_content", "") or "",
            content=narrative)

    def _drive_handle_done(self, st: "_DriveState", ev: Any) -> None:
        """done 阶段（R4-3 2026-09-19 提取——行为保持）。

        轮级收尾（2026-08-13 复审修正）：每轮 done 都收尾当前轮——
        content 正常：该轮叙述（若有且与 content 不同）保留 + content 入
        outputs（去重）；content is None（工具轮）：该轮叙述保留；CANCELLED_
        MARKER：取消前叙述保留。消息收集：最终文本条目由 _drive_finalize
        统一追加（SessionLog append_assistant——含 reasoning_content）。
        """
        if ev.content and ev.content != CANCELLED_MARKER:
            current = "".join(st.current_parts)
            if current and current != ev.content:
                st.outputs.append(current)
            st.outputs.append(ev.content)
            st.final_content = ev.content  # 落盘 assistant 消息用（未装饰）
        elif ev.content == CANCELLED_MARKER:
            if st.current_parts:
                st.outputs.append("".join(st.current_parts))
        else:  # content is None（工具轮）
            if st.current_parts:
                st.outputs.append("".join(st.current_parts))
        st.current_parts = []
        if ev.usage:
            st.usage = ev.usage

    def _drive_finalize(self, subagent_id: str, st: "_DriveState") -> SubAgentResult:
        """收尾阶段（R4-3 2026-09-19 提取——行为保持）。

        输出组装（含同步拒绝说明/实际工具调用摘要）+ 终稿条目落盘 + 独立
        记账语义（详见原注释——搬迁保留）。
        """
        # T2：进度终态标记（后台任务专用；同步调用 st.progress=None → 跳过）
        if st.progress is not None:
            st.progress.mark(st.status)
        output = "\n".join(st.outputs).strip() or "(无输出)"
        # 同步拒绝优雅错误（2026-08-03——设计风格：不掩盖、可恢复、引导解决）
        if st.sync_denied_notes:
            output += "\n\n" + "\n\n".join(st.sync_denied_notes)
        # 附实际工具调用摘要（2026-08-03——防幻觉可追溯）：
        # 父代理/用户可见子代理真实做了什么——"执行了 shell"类编造可被识破
        if st.tool_calls:
            output += "\n\n[子代理实际调用] " + "; ".join(st.tool_calls)
        # 独立记账（2026-08-19 语义收敛——子代理成本进自己的 tracker——save
        # 落盘——不跨层汇总——审计清晰）；A′2（2026-09-12）：记账已由子循环
        # usage_sink 自动完成（build_loop 注入 sub_tracker）——此处不再手工
        # add（防双记）。2026-09-14（P9.2）：此前此处另存 _pending_usage 并由
        # drain_usage 取回——生产零消费（死码）已删；usage 经
        # SubAgentResult.usage 结构化回传，由消费方自行审计
        # 消息收集：最终 assistant 文本条目（2026-08-19 阶段3——SessionLog
        # append_assistant——含 reasoning_content 键（空串——与主代理结构
        # 同构——resume 逐轮成本恢复基础）；has_tool_calls 语义 = 本轮是否
        # 有工具调用（对齐主代理 append_assistant 契约））
        if st.final_content is not None:
            st.msg_log.append_assistant(
                st.final_content,
                reasoning="",
                has_tool_calls=bool(st.tool_calls))
        # T1 结构化结果协议（2026-10-04）：机械提取产出物 + 终稿首行摘要。
        # 全空 ⇒ 对应字段 None ⇒ 信封不注入块（旧行为逐字节不变——兼容性
        # 铁律）；next_suggestions 本轮留空（字段预留——开关②：模型自报须
        # 改子代理提示词，属 prompt 资产变更，单独立项）。
        _artifacts = extract_artifacts(st.msg_log.to_list()) or None
        _summary = None
        if st.final_content:
            _lines = st.final_content.strip().splitlines()
            if _lines:
                _summary = _lines[0].strip()[:120] or None
        _info = self._active.get(subagent_id, {})
        _scope = _info.get("scope")
        _tracker = _info.get("tracker")
        _cost = None
        try:
            if _tracker is not None and callable(getattr(_tracker, "to_dict", None)):
                _cost = _tracker.to_dict()
        except Exception:  # noqa: BLE001 —— 成本摘要失败不阻断结果
            _cost = None
        result = SubAgentResult(
            status=st.status,
            output=output,
            subagent_id=subagent_id,
            depth=_info.get("depth", 1),
            usage=st.usage,
            child_scope_id=(getattr(_scope, "scope_id", None)),
            cost=_cost,
            # 持久化消息日志（2026-08-16——落盘源；2026-08-19 阶段3——
            # SessionLog 收集——与主代理同构）
            messages_log=st.msg_log.to_list(),
            final_content=st.final_content,
            # T1：结构化块（None = 不注入信封）
            summary=_summary,
            artifacts=_artifacts,
            next_suggestions=None,
        )
        # 不再向父事件流发射子结果摘要事件（去父身份/父事件依赖；
        # 名单状态由 roster backend 维护）。
        return result


class SubAgentRegistry:
    def __init__(self, manager):
        self._manager = manager

    def __getattr__(self, name):
        if name == "_manager":
            raise AttributeError(name)
        manager = object.__getattribute__(self, "_manager")
        try:
            return object.__getattribute__(manager, name)
        except AttributeError:
            return manager.__getattr__(name)

    def __setattr__(self, name, value):
        if name == "_manager":
            object.__setattr__(self, name, value)
        else:
            setattr(object.__getattribute__(self, "_manager"), name, value)

    def _allocate_subagent_id(self, subagent_id, loaded, do_persist) -> str:
        """id 分派：续接沿用 / 显式保留 / 持久随机预留 / 非持久随机。"""
        if subagent_id and loaded:
            # 续接：沿用既有会话 id（名单成员校验由控制协议入口负责）
            pass
        elif subagent_id:
            # 显式指定（后台任务关联用）：保留更符合直觉
            pass
        elif do_persist:
            if self._deps.session_mgr is None:
                # 无会话存储（无状态降级）：仍需唯一管理 id（列表/名单键）
                return self._new_subagent_id()
            # reserve_sid 为存储协议契约；缺接口 fail-visible（不再以
            # 全量 load 探测回退——Phase A 零兼容）。
            _reserve = getattr(self._deps.session_mgr, "reserve_sid", None)
            if not callable(_reserve):
                raise TypeError(
                    "SessionStore 必须实现 reserve_sid(session_id)；"
                    "旧存储不支持 load 探测回退")
            for _ in range(MAX_ID_ALLOC_ATTEMPTS):
                candidate = new_session_id(prefix="sub-")
                if _reserve(candidate):
                    return candidate
            raise RuntimeError(
                "无法分配唯一子代理会话 id："
                f"连续 {MAX_ID_ALLOC_ATTEMPTS} 次 reserve_sid 冲突")
        else:
            subagent_id = self._new_subagent_id()
        return subagent_id

    # ---- P1 R2：child live feed 生命周期/事件发布 ------------------------

    def _create_child_live(self, subagent_id: str,
                           sub_ctx: Any) -> dict[str, Any]:
        """创建 child LiveSessionFeed + 绑定子 Context durable 提交观察者。

        此时尚未向 Host 注册（先持久化启动最小 meta/事件，再注册——避免
        可发现但 durable 不可解析的窗口）。调用方负责 register/close。
        """
        from deeparche.orch.service.live_feed import LiveSessionFeed

        feed = LiveSessionFeed(session_id=str(subagent_id), generation=1)
        live: dict[str, Any] = {
            "feed": feed,
            "ctx": sub_ctx,
            "listener": None,
            "registered": False,
            "sink": getattr(self._deps, "live_feed_sink", None),
        }

        def _listener(ev: Any, _feed: Any = feed) -> None:
            try:
                if _feed.closed:
                    return
                data = ev.to_dict() if hasattr(ev, "to_dict") else {}
                if not isinstance(data, dict):
                    return
                payload = data.get("payload")
                _feed.publish_durable(
                    seq=data.get("seq", getattr(ev, "seq", None)),
                    kind=str(data.get("kind",
                                     getattr(ev, "kind", "")) or ""),
                    payload=payload if isinstance(payload, dict) else {},
                    event_id=str(data.get("event_id") or ""),
                    ts=str(data.get("ts") or ""),
                )
            except Exception:                          # noqa: BLE001 —— 隔离
                pass

        add = getattr(sub_ctx, "_add_event_listener", None)
        if callable(add):
            try:
                add(_listener)
                live["listener"] = _listener
            except Exception:                          # noqa: BLE001 —— 隔离
                live["listener"] = None
        return live

    def _register_child_live(self, live: Any) -> bool:
        if not isinstance(live, dict):
            return False
        feed = live.get("feed")
        sink = live.get("sink")
        register = getattr(sink, "register", None)
        if not callable(register):
            return False
        try:
            ok = bool(register(
                feed,
                work_dir=str(getattr(self._deps, "work_dir", "") or ""),
                owner="subagent"))
        except Exception as exc:                       # noqa: BLE001 —— 可见告警
            warnings.warn(
                f"[subagent] child live feed 注册失败"
                f"（{getattr(feed, 'session_id', '')}）：{exc}",
                RuntimeWarning, stacklevel=2)
            return False
        live["registered"] = ok
        return ok

    def _close_child_live(self, live: Any) -> None:
        if not isinstance(live, dict):
            return
        ctx = live.get("ctx")
        listener = live.get("listener")
        if listener is not None and ctx is not None:
            remove = getattr(ctx, "_remove_event_listener", None)
            if callable(remove):
                try:
                    remove(listener)
                except Exception:                      # noqa: BLE001
                    pass
        live["listener"] = None
        feed = live.get("feed")
        sink = live.get("sink")
        if feed is not None:
            try:
                if not feed.closed:
                    feed.close(reason="closed")
            except Exception:                          # noqa: BLE001
                pass
            unregister = getattr(sink, "unregister", None)
            if callable(unregister):
                try:
                    unregister(feed)
                except Exception:                      # noqa: BLE001
                    pass
        live["registered"] = False

    def _publish_child_ephemeral(self, subagent_id: str, kind: str,
                                 payload: dict | None = None) -> None:
        with self._active_lock:
            info = self._active.get(subagent_id)
            live = info.get("live") if isinstance(info, dict) else None
        feed = live.get("feed") if isinstance(live, dict) else None
        if feed is None or getattr(feed, "closed", True):
            return
        try:
            feed.publish_ephemeral(kind, payload or {})
        except Exception:                              # noqa: BLE001 —— 隔离
            pass

    _TURN_LIFECYCLE_ALLOWED = {
        "running": (None,),
        "retiring": (None, "running"),
        "settled": (None, "running", "retiring"),
    }

    def _publish_child_turn_status(self, subagent_id: str, state: str,
                                   payload: dict | None = None) -> bool:
        """2.3 子代理 turn_status 受锁单调统一发布入口。

        合法序列：running→settled / running→retiring→settled /
        retiring→settled（预取消可直接 retiring，不要求 running 为 retiring
        前置；初始→settled 仅覆盖注册后未发状态即异常的路径）。禁止
        retiring→running；settled 唯一且之后不再发布 running/retiring；
        重复取消/重复 settled 幂等忽略。状态迁移与 feed 发布在同一临界区
        内顺序完成（短锁、非阻塞），保证实时订阅者不见倒退/乱序。
        """
        if state not in self._TURN_LIFECYCLE_ALLOWED:
            return False
        with self._active_lock:
            info = self._active.get(subagent_id)
            if not isinstance(info, dict):
                return False
            prev = info.get("turn_lifecycle")
            if prev not in self._TURN_LIFECYCLE_ALLOWED[state]:
                return False
            info["turn_lifecycle"] = state
            live = info.get("live")
            feed = live.get("feed") if isinstance(live, dict) else None
            if feed is None or getattr(feed, "closed", True):
                return False
            body = dict(payload or {})
            body["state"] = state
            try:
                feed.publish_ephemeral("turn_status", body)
            except Exception:                          # noqa: BLE001 —— 隔离
                return False
            return True

    def _publish_child_stream_event(self, subagent_id: str, ev: Any) -> None:
        """子 AgentLoop StreamEvent -> ephemeral（共享事件映射）。"""
        from deeparche.orch.service.events import ephemeral_from_event
        mapped = ephemeral_from_event(ev)
        if mapped is not None:
            self._publish_child_ephemeral(subagent_id, mapped[0], mapped[1])

    def close(self, subagent_id: str) -> None:
        """清理子代理资源（从活跃表移除）。

        2026-08-19（深度硬闸激活）：子代理关闭时终止其嵌套子代理（递归
        ——子 manager 的 cancel_all 级联孙 loop.cancel——孙代理 close 再
        清理自己的嵌套——沿树传播——不空悬）。

        2026-08-19 修复（真实测试暴露——bg-1 被自己取消）：**不调用子
        manager 的 cancel_all_background**——嵌套 manager 与父共享
        BackgroundRunner——cancel_all() 会取消**所有** running 任务（含
        bg-1 自己——子代理完成时 run_subagent 未返回——任务仍在 running）
        ——误伤自己（"已由用户取消（会话结束）"）。

        2026-08-19（P3' 独立 runner——根治）：子代理有自己的 BackgroundRunner
        ——close 只清理**自己的 runner**（loop.background_runner——残留后台
        任务——不误伤父 runner——共享误伤场景不再存在）；嵌套子代理由
        cancel_all_subagents 递归终止。

        Args:
            subagent_id: 子代理标识
        """
        with self._active_lock:
            info = self._active.pop(subagent_id, None)
            # 卫生①（2026-10-05；R3 收窄）：只清 `_steer_pending`（按 sid 易
            # 累积且无后续消费者）。`_cancel_residuals` **不清未读残值**——
            # 它由 `cancel_residual` 读一次即删（清未读会让 flush 的窄竞态
            # 变成丢数据）；`_bg_progress`/`_bg_sids`/`_bg_labels` 保留
            # （终态查询 `subagent_status(structured=true)` 仍需按 task_id 反查）。
            self._steer_pending.pop(subagent_id, None)
            self._cancelled_sids.discard(subagent_id)
        # S3：本 child 子树内待决审批先收口（cancelled 经 origin port 写
        # 唯一终态；等待线程被唤醒——不空挂、不留 pending）。
        broker = getattr(self, "_approval_broker", None)
        if broker is not None:
            broker.cancel_scope(subagent_id, reason="cancelled",
                                decider="subagent_close")
        # B2 2026-10-21：子代理自己的常驻进程（owner=子会话 id）随 close 收口；
        # 父 runtime 的进程不受影响（owner 过滤）。
        if self._deps.work_dir:
            try:
                from deeparche.core.process import stop_all_processes
                stop_all_processes(self._deps.work_dir, owner=subagent_id)
            except Exception:
                pass
        sub_loop = info.get("loop") if info else None
        sub_manager = info.get("sub_manager") if info else None
        # W0-2（2026-10-06）：智能体级实例资源回收（产品装载器返回的句柄——
        # 如子级 MCP 连接）。先于后台清理调用（先断开外部资源，再收内部任务）。
        _teardown = getattr(sub_loop, "_agent_instance_teardown", None) if sub_loop else None
        if _teardown is not None:
            try:
                _teardown()
            except Exception:
                pass
        # 独立 runner 残留清理（自己的容器——安全——不误伤父）
        if sub_loop is not None:
            sub_runner = getattr(sub_loop, "background_runner", None)
            if sub_runner is not None:
                try:
                    sub_runner.cancel_all()
                except Exception:
                    pass
        if sub_manager is not None:
            # S3 TreeScope：递归 close 子 manager（不只是 cancel）——子实例
            # 的 journal/MCP teardown/owner 进程/pending 全部收口；幂等。
            _close_all = getattr(sub_manager, "close_all", None)
            if callable(_close_all):
                _close_all()
            else:
                sub_manager.cancel_all_subagents()
        # P3 2B：子实例事件日志收口（flush + 停线程；崩溃时已写事件可重放）
        _event_journal = info.get("event_journal") if info else None
        if _event_journal is not None:
            try:
                _event_journal.close()
            except Exception:
                pass
        # S3 TreeScope：既有清理完成后，幂等关闭子 scope 一次（scope 持有
        # session_lease closer——按同 owner 释放子租约；closer 失败可见）。
        _scope = info.get("scope") if info else None
        if _scope is not None:
            _close_scope = getattr(_scope, "close", None)
            if callable(_close_scope):
                try:
                    _close_scope()
                except Exception as scope_exc:          # noqa: BLE001
                    warnings.warn(
                        f"[subagent] close 子 scope 失败: {scope_exc}",
                        RuntimeWarning, stacklevel=2)
        # P1 R2：child live feed 收口（detach 监听 + close + Host 注销）
        _live = info.get("live") if info else None
        if _live is not None:
            try:
                self._close_child_live(_live)
            except Exception:                          # noqa: BLE001
                pass

    def close_all(self) -> int:
        """递归 close 本 manager 的整棵活跃子树（幂等）。

        先级联取消（loop/process/pending），再逐个 `close(sid)`（journal/
        MCP teardown/runner/owner 进程/pending），子 manager 递归同路径。
        返回关闭的**直接**活跃条目数（诊断用；孙代由各自父统计）。
        """
        self.cancel_all_subagents()
        with self._active_lock:
            ids = list(self._active)
        for sid in ids:
            self.close(sid)
        return len(ids)

    def format_result(self, result: SubAgentResult) -> str:
        """结构化结果包装（后台完成注入 / 工具返回共用的**单源格式化**）。

        2026-09-10（Phase 1 去重）：公开为格式单源——builtin 工具的成功
        路径委托到本方法（此前两处各写一份模板与 session 注入逻辑）。

        Args:
            result: run_subagent 结果

        Returns:
            <subagent_result> 文本
        """
        # 单源委托（0.8.0 审计 B5——core/subagent_result 唯一实现；
        # session/label 属性注入逻辑与 builtin 回退路径字节一致）
        # T1（2026-10-04）：结构化块透传（summary/artifacts/next_suggestions；
        # 缺省 None ⇒ 信封与旧实现逐字节相同）。
        return format_subagent_result(
            result.status, result.depth, result.output,
            session_id=result.session_id,
            label=getattr(result, "label", None),
            summary=getattr(result, "summary", None),
            artifacts=getattr(result, "artifacts", None),
            next_suggestions=getattr(result, "next_suggestions", None))

    def cancel_residual(self, task_id: str) -> str | None:
        """取 `flush=True` 取消时保存的残值（T4——**读一次即删**；无 ⇒ None）。

        R3（2026-10-05）：残值**只经本方法**交付（不写进取消原因——避免
        "产出内容"混入"取消原因"字段、以及同一产出呈现两次）。读时 `pop`
        ⇒ 单次交付、不累积；`close(sid)` **不**清理未读残值（消除 close 与
        本次读取之间的窄竞态——读得到才删）。
        """
        with self._active_lock:
            return self._cancel_residuals.pop(task_id, None)


class SubAgentManager:
    """子代理调度器——主智能体侧的**调用与生命周期管理**（2026-08-19 语义定稿；
    2026-10-13 表述校准）。

    语义（一句话）：**子代理 = 另一个完整的主代理实例，能力与实现同主代理**；
    它由本主代理**经 `subagent` 工具**启动并操控 ⇒ 在本侧呈现为一次工具调用。
    本类只承载**调用侧**职责——生命周期 / 审批上浮 / 配额 / 参数白名单 /
    类型注册表——**不削减子代理的能力**（工具集按自身 effective config、配置走配置链、
    会话与记账完整独立）。

    使用方式（装配层）：
        mgr = SubAgentManager(
            SubAgentDeps(parent_loop=loop, parent_registry=tools, ...),
            SubAgentPolicy(configs=preset_subagent_configs, ...),
        )
        register_subagent_tool(tools, mgr)   # 工具接口（builtin 薄封装）
        # 子智能体成本独立记账（各自会话——不跨层汇总）
    """

    def __init__(self, deps: SubAgentDeps, policy: SubAgentPolicy) -> None:
        """初始化子代理调度器（R4-2 2026-09-18——两对象入参）。

        Args:
            deps: 协作者与环境（SubAgentDeps——装配注入；嵌套经 replace 派生）
            policy: 行为策略与提示（SubAgentPolicy——类型表/限额/开关/模板）

        嵌套构造：`dataclasses.replace(deps, parent_loop=..., ...)` +
        `replace(policy, depth=+1)`——只改差异字段（手抄漏传结构性免疫）。
        归一/校验见 dataclass __post_init__（单点——replace 亦经此）。
        """
        self._deps = deps
        self._policy = policy
        # 活跃子代理表：subagent_id → {"loop", "context", "depth"}
        self._active: dict[str, dict[str, Any]] = {}
        # 成本独立记账（DEC-000130）：父不保存 child ledger/子结果摘要；
        # child 成本由产品从名单+子会话 cost_data 独立展示。
        # 2026-08-14（生产就绪）：_active 读写统一加锁——此前插入/删除无锁、
        # list_active 无锁遍历（并发 pop 期间遍历可 RuntimeError: dictionary
        # changed size during iteration）；配额检查 len 读取也纳入（与
        # _quota_lock 嵌套顺序固定为 quota→active——无死锁路径）
        self._active_lock = threading.Lock()
        # 后台任务标签（2026-09-10 label 白名单补齐——bg id → label——展示用）
        self._bg_labels: dict[str, str] = {}
        # T2 进度快照（2026-10-04——sid → _SubAgentProgress；**不进会话前缀**）
        self._bg_progress: dict[str, Any] = {}
        # bg task_id → sid（status_background 由 task_id 反查进度）
        self._bg_sids: dict[str, str] = {}
        # T4 取消残值（2026-10-05——task_id → 部分产出文本；flush 专用）
        self._cancel_residuals: dict[str, str] = {}
        # T3（2026-12-29）：预启动取消凭据——取消/级联在子 loop.run_stream
        # 真正启动前到达时保留，_drive 不启动新回合（fresh token 不丢取消）。
        self._cancelled_sids: set[str] = set()
        # T5 转向/插话待投递队列（2026-10-05——**sid → [message]**；由
        # `steer_background`（调用方线程）入队、`_drive`（子代理线程）出队并
        # `context.inject` ⇒ **loop 侧串行点**——与 `build_messages` 同线程，
        # 一次性通知已事件化，append/投影串行）
        self._steer_pending: dict[str, list[str]] = {}
        self._quota_lock = threading.Lock()
        # 名单状态（core.state.StateStore 协议；默认本 manager 私有内存——
        # per-scope/backend，不共享全局 store；注入 getter 可选）
        from deeparche.core.state import InMemoryStateStore
        self._own_state_store = InMemoryStateStore()
        self._state_getter: Callable[[], Any] | None = deps.state_getter
        self._roster_lock = threading.RLock()
        # S3：树级审批单源（root manager 创建；嵌套原样继承同一 broker）。
        # 旧 `_pending_approvals` 双决策路径已删除——pending/decision 只经
        # broker；origin port 仍是唯一 terminal 写者。
        _broker = getattr(deps, "approval_broker", None)
        if _broker is None:
            # root 在 register/pending 视图时经 manager._root_session_id() 动态
            # 解析（构造期不调用 getter——产品装配期 runtime 尚未完成初始化）
            _broker = ApprovalBroker()
        self._approval_broker = _broker

        # 组合化服务（Phase 5——显式依赖注入，零继承；委托经 __getattr__）
        self._gate = SubAgentGate(self)
        self._factory = SubAgentFactory(self)
        self._driver = SubAgentDriver(self)
        self._registry_svc = SubAgentRegistry(self)
        self._sessions = SubAgentSessionService(self)
        self._roster = SubAgentRosterService(self)
        self._background = SubAgentBackgroundService(self)
        self._approval = SubAgentApprovalService(self)
        self._models = SubAgentModelService(self)
        self._services = (self._gate, self._factory, self._driver,
                          self._registry_svc, self._sessions, self._roster,
                          self._background, self._approval, self._models)

    # ---- 动态当前上下文（无父授权/无重绑补丁） ------------------------
    def _parent_loop(self) -> Any:
        getter = self._deps.parent_loop_getter
        if callable(getter):
            loop = getter()
            if loop is not None:
                return loop
        return self._deps.parent_loop

    def _parent_session_id(self) -> str:
        getter = self._deps.session_id_getter
        if callable(getter):
            sid = getter()
            if sid:
                return str(sid)
        return str(self._deps.session_id or self._deps.parent_session_id or "")

    def _root_session_id(self) -> str:
        """当前根会话 id（动态 provenance 单源，非授权依据）。

        解析顺序：root_session_id_getter 非空 → 静态 root_session_id →
        当前 parent/session_id。根 manager 随主会话切换；嵌套 manager
        getter=None 且 root_session_id 固化创建时树根。
        """
        getter = self._deps.root_session_id_getter
        if callable(getter):
            root = getter()
            if root:
                return str(root)
        return str(self._deps.root_session_id
                   or self._parent_session_id() or "")

    def bind_state_getter(self, getter: Callable[[], Any] | None) -> None:
        """绑定名单 StateStore getter（注册 API 注入；None = 回落私有内存）。"""
        self._state_getter = getter






    # ---- 生命周期 --------------------------------------------------



    # ------------------------------------------------------------------
    # run_subagent 生命周期分段（2026-08-26 审计任务F——520 行单方法拆分）。
    # 阶段间共享量经显式参数传递；拒绝分支经 _SubagentDeny 短路；
    # 副作用顺序（尤其配额消耗先于供应商校验的原始时序）逐点保留。
    # 行为锚 = tests/test_subagent.py 全套件（1487 行深覆盖）。
    # ------------------------------------------------------------------


    # ---- 白名单参数校验 / 授权审批包装（2026-09-10 补齐）------------





    def __getattr__(self, name):
        """组合委托：未命中自身属性时，按服务顺序查找（原始描述符，无递归）。"""
        if name.startswith("__"):
            raise AttributeError(name)
        for svc in object.__getattribute__(self, "__dict__").get("_services", ()):
            cls = type(svc)
            for base in cls.__mro__:
                if name in base.__dict__:
                    return base.__dict__[name].__get__(svc, cls)
        raise AttributeError(name)

    def run_subagent(
        self,
        task: str,
        subagent_type: str | None = None,
        confirm_handler: Callable[[Any], str] | None = None,
        allow_pending: bool | None = None,
        # 有状态子代理（2026-08-16 理论 v4）：
        subagent_id: str | None = None,
        persistent: bool | None = None,
        # 预生成 sid 场景（2026-08-18）：fresh_id=True 跳过续接查询
        fresh_id: bool = False,
        # hooks 开关（False = 不开 hooks；True/缺省 = 配置链加载）
        hooks: bool = True,
        # 模型选择（受 [subagent] allow_model_change 全局开关约束）：
        provider: str | None = None,
        model: str | None = None,
        thinking_effort: str | None = None,
        # 白名单补齐（2026-09-10——模型可见参数；0.50.0 Phase 4 收窄语义）：
        # max_turns: 本次子代理轮次（0 = 不限制；优先级：工具参数 > 类型
        #   类型预设 [agent].max_turns > 全局 [agent] max_turns > 缺省不限；
        #   [subagent] max_turns_max > 0 时超限拒绝）
        # label: 人类可读标签（结果信封/后台状态/持久会话名）
        # only_tools: 本次视图收窄（缺省=不收窄；[]=空集；不存储/不跨 resume）
        # exclude_tools: 本次追加排除（缺省/[]=不排除；exclude 胜出）
        max_turns: int | None = None,
        label: str | None = None,
        only_tools: list[str] | None = None,
        exclude_tools: list[str] | None = None,
        # 内部：名单记录模式（sync/background；不属模型参数）
        _entry_mode: str = "sync",
    ) -> SubAgentResult:
        """执行子代理（同步——spawn+wait 合一，工具即子代理路线）。

        流程（2026-08-26 任务F 分段化——语句逐字搬移，副作用顺序保留）：
          ⓪ 创建闸（enabled/max_depth）→ denied 直接返回（不耗配额）
          ① 审批通道默认 → 门控+装载+id 分派（_phase_gate_and_load）
          ② llm/模型解析（_phase_prepare_llm）
          ④ 子运行时构建（_phase_build_child）
          ⑤ 续接恢复（_phase_restore_session）
          ⑥ 活跃表注册 → _drive 驱动 → 持久化发布 → finally close

        Args:
            task: 子任务描述（自包含——子代理无父上下文可见性）
            subagent_type: 子代理类型（None = 第一个配置）
            confirm_handler: 决策回调；None = 审批上浮通道（恒上浮）
            allow_pending: 允许审批事件通道（缺省恒 True——逐层上浮用户）

        Returns:
            SubAgentResult（结构化回传；usage 结构化回传 + 子代理独立记账）
        """
        # 创建闸（enabled/max_depth）：早于配额/供应商解析/子装配；不建 child、
        # 不耗配额。工具 schema 在注册期已固定，不随 depth/结果变化。
        denial = self.creation_denial()
        if denial is not None:
            return SubAgentResult(
                status="denied", output=denial, subagent_id="",
                depth=self._policy.depth)
        # 审批通道默认：恒开启 pending（2026-08-19 用户定稿——不再依赖容器存在性）
        if allow_pending is None:
            allow_pending = True
        # 本次子运行实例 owner：每次 run_subagent 新枚不可复用（root 一枚；
        # persistent 再 resume / fork 分支各运行各自新枚）。
        child_owner = f"child-{uuid.uuid4().hex}"
        _claim_box: dict = {}
        _child = None
        _live = None
        _start_persisted = False
        _final_persisted = False
        _active_registered = False
        try:
            cfg, do_persist, roster_record, loaded, messages_log, subagent_id = (
                self._phase_gate_and_load(
                    subagent_type, subagent_id, persistent,
                    model, thinking_effort, fresh_id,
                    owner_id=child_owner, claim_box=_claim_box))

            # 参数校验（max_turns / label / only_tools / exclude_tools——
            # 可感知拒绝；invocation 只做本次视图收窄，不做授权宇宙校验）
            norm_label, inv_only, inv_exclude = self._validate_tool_args(
                max_turns, label, only_tools, exclude_tools)
            # invocation 不存储、不跨 resume：续接未重新传参时回到子代理
            # 自身 effective tool policy（无 checkpoint.tools_grant 读取）。

            # 嵌套深度（展示语义——根 manager=0——子=1——孙=2）
            depth = self._policy.depth + 1

            llm, _parsed_spec, _parsed_model = self._phase_prepare_llm(
                cfg, provider, model, thinking_effort, subagent_id=subagent_id)
            _child = self._phase_build_child(
                cfg, llm, hooks, _parsed_spec, _parsed_model,
                max_turns=max_turns, only_tools=inv_only,
                exclude_tools=inv_exclude, subagent_id=subagent_id,
                restore=loaded, persist=do_persist,
                writer_owner=child_owner)
            system = _child.system
            sub_ctx = _child.context
            sub_loop = _child.loop
            sub_manager = _child.manager
            sub_tracker = _child.tracker

            # 续接恢复（P4/Phase D：assembler 按窗口/UNBOUNDED 重建——唯一路径）
            # RES-094：persistent 恢复走统一函数（传 entry_id——不得重新生成）。
            if loaded:
                restore_persistent_entries(
                    sub_ctx,
                    (loaded.get("checkpoint") or {}).get("persistent", []))
                _comp = getattr(sub_loop, "compaction", None)
                if _comp is not None:
                    from deeparche.orch.transcript import turn_dicts
                    _comp.sync_index_from(turn_dicts(
                        loaded.get("transcript") or []))
                from deeparche.llm.pricing import is_current_cost_schema
                _cd = loaded.get("cost_data") or {}
                if isinstance(_cd, dict) \
                        and is_current_cost_schema(_cd.get("schema")):
                    sub_tracker.restore_from(_cd)

            # T2（2026-10-04）：进度对象绑定**既有** CostTracker（成本单源——
            # 与 subagent_session 用量同源，不新建第二本账）；同步调用无
            # 进度对象 → 跳过（零开销）
            _prog = self._bg_progress.get(subagent_id)
            if _prog is not None:
                _prog.attach_tracker(sub_tracker)
                # T2 修正（P1-4）：max_turns 绑**生效值**（sub_loop.max_turns
                # ——工具参数 > 类型配置 > 全局 > 0），非工具参数原样——
                # turns_used 与它必须同一把尺
                _prog.set_max_turns(getattr(sub_loop, "max_turns", 0))

            # P1 R2：启动即创建 child live feed（先挂 durable 监听，暂不注册
            # Host）；启动最小 durable meta/index + sys_subagent_start 事件
            # 成功后，再注册到共享 Host（避免可发现但 durable 不可解析窗口）。
            _live = self._create_child_live(subagent_id, sub_ctx)
            if do_persist:
                _start_persisted = bool(self._persist_child_start(
                    loaded, subagent_id, sub_ctx, system, cfg, sub_tracker))
                if _start_persisted:
                    sub_ctx.append_control("sys_subagent_start", {
                        "subagent_id": subagent_id,
                        "agent": cfg.name,
                        "parent": self._parent_session_id(),
                        "root": self._root_session_id(),
                        "mode": "resume" if loaded else "fresh",
                    })
            self._register_child_live(_live)

            # 存储流**活列表**（顺序契约 2026-10-19——与主代理同一契约）：
            # existing + user，随后由 `_drive` 以 `SessionLog(msgs)` **写穿**
            # （工具消息产生即写）⇒ 压缩标记落在**真实压缩点**。
            # 此前在落盘时拼装（`existing + [user] + result.messages_log`）
            # ⇒ 标记位置无意义（与主代理曾有的缺陷同源）。
            # Phase C：existing 只来自 `load_window.transcript`（窗口/尾页/
            # 显式 UNBOUNDED）；不是第二条持久化/展示全量路径。
            from deeparche.orch.transcript import turn_dicts
            _msgs: list[dict] = (
                turn_dicts(loaded.get("transcript") or []) if loaded else [])
            _msgs.append({"role": "user", "content": task})
            with self._active_lock:
                self._active[subagent_id] = {"loop": sub_loop, "context": sub_ctx,
                                             "depth": depth,
                                             "type": cfg.name,
                                             "tracker": sub_tracker,
                                             "sub_manager": sub_manager,
                                             "event_journal": _child.event_journal,
                                             "scope": _child.scope,
                                             # P1 R2：child live feed 句柄（close 收口）
                                             "live": _live,
                                             # PLAN-000500 G1：子会话 start 快照
                                             # 基座（persist 与 begin 共用同一 dict）
                                             "snapshot_checkpoint": copy.deepcopy(
                                                 (loaded.get("checkpoint")
                                                  if loaded else {}) or {}),
                                             # 2.3：受锁单调 turn_status 生命周期
                                             "turn_lifecycle": None,
                                             "msgs": _msgs}
            _active_registered = True
            result: SubAgentResult | None = None
            try:
                if roster_record:
                    self._roster_on_start(
                        subagent_id, cfg, mode=_entry_mode, depth=depth,
                        max_turns=int(getattr(sub_loop, "max_turns", 0) or 0),
                        label=norm_label)
                result = self._drive(subagent_id, task, confirm_handler,
                                     allow_pending, msgs=_msgs)
                result.label = norm_label  # 结果信封/展示（2026-09-10）
                # 持久化落盘 + session 回传信号
                self._persist_child_session(loaded, subagent_id, task, result,
                                            sub_loop, system, cfg, do_persist,
                                            label=norm_label)
                _final_persisted = True
                if roster_record:
                    self._roster_on_finish(
                        subagent_id, result, label=norm_label,
                        progress=(_prog.snapshot() if _prog is not None
                                  else None))
                # 2.2/REPORT-001059：唯一 settled 发布点在持久化/roster 成功或
                # 异常终态确定之后（_drive 不再提前发布 settled）。
                self._publish_child_turn_status(
                    subagent_id, "settled",
                    {"status": result.status,
                     "cancelled": result.status == "cancelled"})
                return result
            except Exception as exc:
                # 终态判定：已持久化 result 终态不被 error/cancelled 覆盖；
                # 未持久化按 sub_loop.is_cancelled 计算 cancelled/error。
                if _final_persisted and result is not None:
                    _settle_status = str(
                        getattr(result, "status", "") or "error")
                else:
                    _settle_status = "error"
                    try:
                        _cred = getattr(sub_loop, "is_cancelled", False)
                        _cancelled = bool(
                            _cred() if callable(_cred) else _cred)
                    except Exception:                      # noqa: BLE001
                        _cancelled = False
                    if _cancelled:
                        _settle_status = "cancelled"
                if result is not None \
                        and str(getattr(result, "status", "")) \
                        != _settle_status:
                    result.status = _settle_status
                if _start_persisted and not _final_persisted:
                    try:
                        self._persist_child_start(
                            loaded, subagent_id, sub_ctx, system, cfg,
                            sub_tracker, status=_settle_status)
                    except Exception as mark_exc:          # noqa: BLE001
                        warnings.warn(
                            f"[subagent] 失败路径更新子会话状态失败"
                            f"（{subagent_id}）：{mark_exc}",
                            RuntimeWarning, stacklevel=2)
                if roster_record:
                    if _final_persisted and result is not None:
                        _roster_result = result
                    else:
                        _roster_result = SubAgentResult(
                            status=_settle_status,
                            output=f"子代理执行异常: {exc}",
                            subagent_id=subagent_id,
                            depth=depth,
                            usage=(getattr(result, "usage", None)
                                   if result is not None else None),
                            cost=(getattr(result, "cost", None)
                                  if result is not None else None),
                            label=norm_label)
                    try:
                        self._roster_on_finish(
                            subagent_id, _roster_result, label=norm_label,
                            progress=(_prog.snapshot() if _prog is not None
                                      else None))
                    except Exception as roster_exc:        # noqa: BLE001
                        warnings.warn(
                            f"[subagent] 名单错误写回失败: {roster_exc}",
                            RuntimeWarning, stacklevel=2)
                        try:
                            self._roster_on_error(
                                subagent_id, f"子代理执行异常: {exc}")
                        except Exception as roster_exc2:   # noqa: BLE001
                            warnings.warn(
                                f"[subagent] 名单错误写回失败: {roster_exc2}",
                                RuntimeWarning, stacklevel=2)
                self._publish_child_turn_status(
                    subagent_id, "settled",
                    {"status": _settle_status,
                     "cancelled": _settle_status == "cancelled"})
                raise
            finally:
                self.close(subagent_id)
        except _SubagentDeny as deny_exc:
            return deny_exc.result
        finally:
            # 失败路径：active/scope 尚未接管时按同 owner 释放预占 claim；
            # 若子装配已建 scope（scope 持有租约 closer）先幂等 close。
            if not _active_registered:
                if _live is not None:
                    try:
                        self._close_child_live(_live)
                    except Exception:                      # noqa: BLE001
                        pass
                _scope = (getattr(_child, "scope", None)
                          if _child is not None else None)
                if _scope is not None:
                    try:
                        _scope.close()
                    except Exception as scope_exc:      # noqa: BLE001
                        warnings.warn(
                            f"[subagent] 失败路径关闭子 scope 失败: {scope_exc}",
                            RuntimeWarning, stacklevel=2)
                _claimed = str(_claim_box.get("sid") or "")
                if _claimed:
                    _release = getattr(
                        self._deps.session_mgr, "release_writer", None)
                    if callable(_release):
                        try:
                            _release(_claimed, child_owner)
                        except Exception as rel_exc:    # noqa: BLE001
                            warnings.warn(
                                f"[subagent] 失败路径释放子租约失败"
                                f"（{_claimed}）: {rel_exc}",
                                RuntimeWarning, stacklevel=2)




















        # T2 修正（P1-2）：**此处不计数**——done 一条 run_stream 至多一次，
        # 且其 usage 为**整条 run 的累计值**（工具轮不产 done）⇒ 在此计数会
        # 让轮数恒为 1、运行中 token 恒 0。轮次/token 改由 `usage` 事件
        # （每次 LLM 调用恰一次、增量值）单源计入。
