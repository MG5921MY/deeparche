# DeepArche Architecture

## Overview

DeepArche is organized into a layered modular architecture with strict dependency rules to ensure maintainability and prevent circular dependencies.

**核心理论（2026-08-16 文档化——理解本项目只需这几行）**：

- `Harness = Context Manager + Tool Registry + Agent Loop`；`Agent = Harness + LLM`——
  控制层与推理层分离，框架不绑定任何特定 LLM
- 三模块硬边界：上下文管理 / 工具接入 / 循环控制——职责不混
- 缓存红线：发给模型的开头部分（system）字节稳定；动态内容只经 user 消息注入
- 8 段式提示词组装：每轮 LLM 看到的上下文由 ContextManager 精细控制
- 平台/产品边界（S3 2026-09-12）：平台（core/llm/orch/builtin）零约定、
  不依赖产品；产品（product/*）读取约定并组合平台能力——依赖单向
  （core → llm → orch/builtin → product），守卫全绿（白名单为空）

**分层（2026-09-12 平台/产品定版）**：

> 2026-08-16：TUI 已归档至 `code/archived/tui/`（冻结单独重设计——交互
> 未达生产水平；发行包不含）。当前唯一受支持展示层为 CLI（product/cli）。

```
平台（零约定）: core（引擎） → llm（协议） → orch（通用编排） + builtin（通用工具）
产品（吃约定）: product（产品编排 assembly/config/agents/actions/approval/
              checkpoint/revert/instructions → api 服务契约 → cli 展示 + tools 接线）
```

## Layer Structure（机器生成区——2026-08-16 起由 gen_feature_tree.py 维护）

> 本节全部内容由 `python scripts/gen_feature_tree.py --write` 生成：
> 分层模块树（模块 docstring 首行 = 功能一句话）+ 接入点总览（命令/
> 工具/CLI 参数/配置键/公开 API/测试套件）+ Mermaid 图（依赖图与
> 模块树——纯可选输出，由同一脚本渲染）。
> 漂移检测：`python scripts/check_feature_tree.py`（挂全量回归——
> 手工修改本节或代码新增模块未同步 → 立即红，提示运行 --write）。

<!-- FEATURE-TREE:START -->

### 分层模块树

*由 gen_feature_tree.py 生成（270 个模块）——模块 docstring 首行 = 功能一句话；每层折叠块，点击展开*

<details open><summary>🧠 <b>core/</b> —— 内核（引擎——零外部依赖）（37 模块）</summary>

| 模块 | 功能 |
|------|------|
| approval.py | 审批端口（M1.2c 2026-10-24）。 |
| atomic.py | 原子替换的**有界重试**（Windows 瞬时占用——**单源**）。 |
| background.py | 后台任务执行底座——工具异步执行的内核能力。 |
| call_grant.py | 运行期工具调用授权（M1.3a 2026-10-23）。 |
| call_lease.py | 工具调用资源租约（M1.3b 2026-10-25）。 |
| command_grammar.py | slash 命令语法：纯数据 + lexer/parser（**core 纯净**）。 |
| command_surface.py | 命令面数据契约（core——不依赖任何 parser/第三方库）。 |
| compaction.py | 上下文压缩模块，支持基于 LLM 的摘要 |
| context.py | 上下文管理模块（缓存友好的对话历史 + 消息序列化） |
| environment.py | Shell 环境探测与执行参数（单源）——供环境快照与工具执行共用。 |
| errors.py | 结构化工具错误码（2026-08-14——dsh 借鉴项 ①：错误码集中单源）。 |
| event_window.py | 有界事件窗口的纯契约（Phase 0）。 |
| file_lock.py | 跨进程 OS 文件锁原语（**单源**——session 租约、输入历史与工作区能力快照共用）。 |
| filters.py | Agent 输出的流式过滤器模块 |
| hooks.py | 钩子系统，用于可观测性和控制 |
| inject_texts.py | 用户通道**注入文案**单源（D2 2026-10-16——提示词可达性收编）。 |
| invariants.py | 运行时不变量 helper（2026-08-14——dsh 借鉴项 ③：不变量文化）。 |
| loop.py | Agent 主循环模块：思考 → 行动 → 观察 |
| media.py | 媒体基础常量与格式判定（core 层——通用文件格式知识，零依赖）。 |
| permission.py | 权限决策最小内核（2026-08-26——最终精简——用户定稿）。 |
| process.py | 进程生命周期单源（2026-10-21——shell 挂起根治）。 |
| provider_error.py | ProviderError —— LLM 传输/认证/配额错误的 durable 分类（0.45.6 Phase 2）。 |
| request_cleanup.py | 请求投影历史清理（请求体预算 / 历史媒体 / 历史工具结果）。 |
| sandbox.py | 沙箱执行——工具执行隔离后端（执行后端定位，非内核六件事）。 |
| session_state.py | SessionState —— 从 EventLog 重建的 durable 会话状态（0.45.6 Phase 3）。 |
| state.py | 状态存储**协议**（内核——纯抽象：零约定、零 I/O）。 |
| subagent_result.py | 子代理结构化结果单源（0.8.0 审计 B5——消除双实现）。 |
| token_estimate.py | Token 估算单源（路线 B 2026-09-13——**回退口径；不参与行为决策**）。 |
| tool_attempt.py | ToolAttempt —— 从 EventLog 派生的工具尝试状态（0.45.6 Phase 1）。 |
| tool_host.py | P6.1 ToolHost：独立 worker process + 一行 JSON IPC。 |
| tool_ipc.py | ToolHost 进程协议 codec：UTF-8 JSON Lines 字节流。 |
| tool_timing.py | ToolTiming —— 从 EventLog 派生的统一工具执行耗时（纯投影）。 |
| tool_worker.py | P6.1 process worker：module:func + UTF-8 JSON Lines 字节协议。 |
| tools.py | 工具注册与执行模块 |
| turn_token.py | TurnToken —— 回合取消的一等凭据（0.45.6 Phase 1）。 |
| turn_transaction.py | TurnTransaction —— 回合终态的显式所有者（0.45.6 Phase 1b）。 |
| types.py | DeepArche 框架核心数据类型定义 |

</details>

<details open><summary>🔌 <b>llm/</b> —— 协议（LLM 适配——只依赖 core）（11 模块）</summary>

| 模块 | 功能 |
|------|------|
| adapter.py | 协议适配器——三协议翻译 + 官方 SDK 委托（非必要不自己做轮子）。 |
| client.py | LLM 客户端——流式事件归一化（SDK 委托后的薄壳）。 |
| constants.py | LLM 连接层默认值单源（2026-09-13——工具默认与信息可见性批次·子项 22）。 |
| fallback.py | FallbackLLM——多 LLM 客户端自动故障转移。 |
| media.py | 媒体协议层——多模态内容到各协议 wire 块的转换与能力门控（llm 层）。 |
| pricing.py | 模型定价和成本跟踪模块 |
| stream_parser.py | SSE 解析公共 helper 模块 |
| protocols/claude.py | claude 协议策略（Phase 2 2026-10-21）。 |
| protocols/common.py | 协议公共转换（Phase 2 2026-10-21）。 |
| protocols/compatible.py | compatible 协议策略（Phase 2 2026-10-21）。 |
| protocols/responses.py | responses 协议策略（Phase 2 2026-10-21）。 |

</details>

<details open><summary>🎛️ <b>orch/</b> —— 平台·通用编排（装配/会话/子代理/服务契约——依赖 core+llm，零约定）（35 模块）</summary>

| 模块 | 功能 |
|------|------|
| approval.py | 审批编排层（2026-08-26——最终精简——规则 + 策略 + 接线；S3 2026-09-12 路径显式化）。 |
| bootstrap.py | Agent 装配（Bootstrap）——编排层的总装工厂 |
| event_journal.py | EventJournal——会话事件日志的唯一磁盘写者（阶段 A，2026-10-22）。 |
| log.py | 会话消息日志（2026-08-05——/sessions revert /sessions resume /save /checkpoint 的数据源； |
| messages.py | 消息 ↔ Turn 重建（平台·纯函数——S3 2026-09-12 自 product/orch/checkpoint 上收）。 |
| model_config.py | 模型配置解析（纯函数——平台零约定：S3 2026-09-12）。 |
| model_descriptor.py | 模型语义描述（平台语义层——展示面的唯一模型编码）。 |
| persist.py | 回合落盘核心（2026-08-19 #5 步骤2——主/子代理共用单源）。 |
| providers.py | 多供应商注册与运行时切换（对齐 Kilo provider 机制）。 |
| resume.py | 会话恢复核心原语（2026-08-19 阶段2——主/子代理共用单源）。 |
| runtime.py | 编排运行时（A′4 2026-09-12——底座卓越核心）。 |
| scope.py | 会话级所有权边界（M1.1 2026-10-23）。 |
| session.py | 会话管理模块，支持缓存友好设计 |
| session_assembler.py | SessionAssembler 通用协议（orch 层；零产品依赖）。 |
| session_journal.py | 会话级 EventJournal 生命周期（orch 单一 helper）。 |
| session_lock.py | 跨进程会话写租约（RES-089——同一 session 单 writable owner）。 |
| sqlite_session.py | SQLite 会话存储后端（PLAN-000446 Phase 1——per-session content）。 |
| stream.py | 流式消费业务逻辑（2026-08-26——自 api/stream.py 迁入——编排层单源）。 |
| subagent.py | 子代理（Subagent）编排模块——多 Agent 调度的编排层归属。 |
| subagent_approval.py | 子代理审批：树级 ApprovalBroker + manager 侧单视图适配。 |
| subagent_background.py | subagent_background —— subagent.py 拆分（批 A，纯搬运）。 |
| subagent_config.py | subagent_config —— subagent.py 拆分（批 A，纯搬运）：类型/结果/解析。 |
| subagent_models.py | subagent_models —— subagent.py 拆分（批 A，纯搬运）。 |
| subagent_sessions.py | subagent_sessions —— subagent.py 拆分（批 A，纯搬运）。 |
| supervisor.py | P6.2 local Supervisor v1：单机 child 托管 + 心跳 + 预算重启。 |
| title.py | 会话标题生成（orch 层——2026-08-19 阶段1 合并：主/子代理共用）。 |
| tool_families.py | 工具族名单（视图元数据——2026-09-10 自 core/tools.py 外迁）。 |
| transcript.py | UI/审计转录与展示投影（Phase B 2026-10-23；T3 2026-10-31 重写投影）。 |
| turn.py | 回合服务（2026-08-05——api 层创建；2026-08-26 迁入 orch 层并收敛 run_turn）。 |
| watcher.py | 文件变更监视器（平台通用——S3 2026-09-12 自 product.orch.instructions 上收）。 |
| service/contract.py | 渲染安全契约（2026-08-05——api 层：展示层的不可信内容处理规则）。 |
| service/events.py | 展示事件协议（2026-08-05——api 层：展示无关的"展示就绪事件"）。 |
| service/live_feed.py | LiveSessionFeed：会话级进程内实时只读事件发布器（generic；无产品依赖）。 |
| service/media.py | 媒体附件构建（2026-08-05 P4——api 展示服务：CLI/TUI 共用的附件解析）。 |
| service/stream.py | 统一流式消费器（2026-08-05——api 层：core.run_stream 原始事件 → 展示就绪事件； |

</details>

<details open><summary>🧰 <b>builtin/</b> —— 平台·通用工具（只依赖 core.tools——约定工具归 product/tools）（25 模块）</summary>

| 模块 | 功能 |
|------|------|
| _bm25.py | BM25 检索（内置会话记忆的检索算法——纯标准库）。 |
| _memory_search.py | 记忆检索共享底座（`memory` / `memory_docs` 共用）。 |
| command_surface.py | 命令面平台 parser（tree-sitter Bash/PowerShell；best-effort，不是完整 shell）。 |
| file_io.py | 文件读写**保真层**（2026-10-03——file_tools 根本修复的底座）。 |
| file_tools.py | DeepArche 内置文件工具模块 |
| ignore_rules.py | ignore 规则单源（gitignore 语义——`grep` / `glob` 共用）。 |
| limits.py | 内置工具默认值单源（2026-09-13——工具默认与信息可见性批次·子任务 A/B）。 |
| mcp.py | MCP（Model Context Protocol）客户端——官方 SDK v2（mcp 2.0.0） |
| memory_docs_tool.py | memory_docs 工具——project/global Markdown 文档记忆（只读）。 |
| memory_tool.py | memory 工具——三 scope 结构化记忆（session/project/global）。 |
| minimal_subagent.py | 极简子代理执行器（通道一——只依赖内核，前台同步执行）。 |
| model_info_tool.py | model_info 工具注册——模型目录查询（builtin 薄封装——2026-08-19 P3'）。 |
| output_store.py | 工具输出落盘（统一能力——2026-09-13 工具默认与信息可见性批次·子任务 B）。 |
| paging.py | 分页渲染小助手（builtin 共享单源——2026-09-15）。 |
| persistent_tool.py | persistent 管理工具族（2026-08-24——模型侧——agent 级——权限链审批） |
| process_tool.py | 常驻进程能力（Phase 2——2026-10-21）。 |
| registry.py | 通用内置工具全集注册（2026-08-04——单一事实源，防工具漂移）。 |
| repo_map.py | Repo Map — 多语言代码符号图 + PageRank 重要性排序（builtin 内置工具）。 |
| shell_manual.py | Shell 操作手册工具（按需阅读，零常驻上下文）。 |
| shell_tool.py | DeepArche 内置 Shell 工具模块 |
| skills.py | 技能管理器与工具族（builtin 独立工具域——2026-08-24 方案 C 定稿） |
| subagent_tool.py | subagent 工具注册——模型可见的子代理调用接口（builtin 底座，不产品化 pack）。 |
| todo_tool.py | todo 工具——任务清单跟踪（对齐 kilo todo.ts：任务分解/状态跟踪）。 |
| webfetch_tool.py | webfetch 工具——URL 抓取（对齐 kilo webfetch.ts：简单文本提取）。 |
| websearch_tool.py | web_search 工具（0.44.0）。 |

</details>

<details open><summary>📦 <b>product/</b> —— 产品层（产品编排/服务契约/展示——第一个产品：harness/CLI）（123 模块）</summary>

| 模块 | 功能 |
|------|------|
| agent.py | DeepArche Agent 门面（生产级同构调用层——教学/嵌入入口）。 |
| config_path.py | 安装期/产品公共配置目录契约（复用 orch.config 单源，不进入 harness）。 |
| api/commands.py | 命令注册表（2026-08-05——api 层：业务命令装配；2026-08-26 薄壳化）。 |
| api/config.py | 前端配置组合适配（API 稳定面薄包装——2026-11-17 OUT-000308）。 |
| api/cost_dto.py | 公共成本 DTO 转换（内部 CostTracker/SessionCostReport/StepCost → 冻结 DTO）。 |
| api/display.py | API 展示面值对象与错误（不依赖具体 Display/Channel）。 |
| api/input_history.py | 输入历史产品 API（workspace-scoped；2026-12-06）。 |
| api/owner.py | RuntimeOwner：展示层的唯一 ProductRuntime 创建/关闭入口。 |
| api/runtime.py | 产品运行时（B3 2026-09-12——对外服务面：任意前端）。 |
| assets/example_assets.py | 示例资产定位器（**单源**——T8 2026-10-06）。 |
| channels/builtin.py | 内置渠道声明（仅 CLI；不启动运行时）。 |
| channels/contract.py | 渠道契约（扩展层；不依赖 product.orch 业务）。 |
| channels/launcher.py | 薄渠道 Launcher：只做发现后的工厂激活与 Display 生命周期。 |
| channels/registry.py | 渠道注册/发现（只登记声明；不 import entry、不启动 transport）。 |
| cli/__main__.py | DeepArche CLI 统一入口（2026-08-16——pip 发行版落地：python -m deeparche.product.cli）。 |
| cli/approval_ui.py | CLI 审批与确认对话框（B3 2026-09-12——自 cli/main.py 拆出）。 |
| cli/auth.py | auth 快速配置向导（2026-08-15 配置层级 v2——R11-b）。 |
| cli/banner.py | CLI 信任展示与历史渲染（B3 2026-09-12——自 cli/main.py 拆出）。 |
| cli/colors.py | CLI ANSI 颜色常量（单源——2026-08-14 P3 边角清理）。 |
| cli/commands.py | CLI 命令处理器模块 |
| cli/consume.py | CLI 反馈与流式消费（B3 2026-09-12——自 cli/main.py 拆出；T5 迁移到 Harness）。 |
| cli/control.py | CLI 控制面：唯一依赖 `deeparche.product.harness` 的会话/回合/命令适配。 |
| cli/display_state.py | CLI 显示模式状态（B3 2026-09-12——跨模块单源）。 |
| cli/history.py | 输出历史（product/cli——Phase 4 2026-10-21 由 core.display 迁入）。 |
| cli/input_stack.py | CLI 输入栈（B3 2026-09-12——自 cli/main.py 拆出）。 |
| cli/main.py | DeepArche CLI 入口点模块 |
| cli/media.py | CLI 媒体与剪贴板输入（B3 2026-09-12——自 cli/main.py 拆出）。 |
| cli/picker.py | 可复用交互式选择器 |
| cli/renderer.py | CLI 输出显示渲染器模块 |
| cli/repl.py | CLI 交互循环（B3 2026-09-12——自 cli/main.py 拆出；T5 迁移到 Harness）。 |
| cli/startup.py | 启动台统一渲染（2026-10-20 · item 2）。 |
| cli/supervise.py | P6.2 CLI adapter：`--supervise` 包装现有 --task / `/sessions resume` 路径。 |
| cli/tasks.py | CLI 任务模式（B3 2026-09-12——自 cli/main.py 拆出；T5 迁移到 Harness）。 |
| harness/bootstrap.py | Harness 启动前只读投影（BootstrapInfo——不建 runtime/journal）。 |
| harness/cmd_service.py | CommandService：既有命令能力的薄公共面（不复制 grammar/parser）。 |
| harness/contracts.py | Harness 契约：read_only/live=False/能力矩阵/跨进程只读句柄。 |
| harness/page.py | 分页 v2 page kernel（PLAN-000476 P0 / PROP-000118；内部单源）。 |
| harness/service.py | HarnessService：session.read/SessionReadHandle 只读/read_only_live_unavailable。 |
| harness/state_access.py | Harness 只读 State Access（R2：read/list/watch）。 |
| harness/state_watch.py | Harness 只读 State Watch（进程级共享 Hub：`.state/` 变化订阅）。 |
| host/harness_host.py | HarnessHost：进程级 Session 生命周期协调器（T3 / PLAN-000406 §15.5）。 |
| manifest/discover.py | 清单包发现（批 C2 2026-09-22）。 |
| manifest/loader.py | 统一清单包加载器（Manifest Pack——批 C1 2026-09-22）。 |
| migrations/registry.py | 迁移清单与元数据（静态声明；不执行任何迁移）。 |
| migrations/session_storage.py | 0.50.10 File 会话 → per-session SQLite 迁移（产品层核心与 CLI）。 |
| orch/agent_config.py | 智能体配置字段注册表与合并状态机（0.50.0 PLAN-000351 Phase 2）。 |
| orch/agents.py | 智能体预设（Agent Preset）编排模块——用户快速设计/编排/分享智能体。 |
| orch/app.py | 产品应用装配层（B3 2026-09-12——自 cli/main.py 下沉）。 |
| orch/approval.py | 产品审批接线（S3 2026-09-12——平台闭包评估 + 产品路径约定）。 |
| orch/approval_api.py | approval_api —— 审批的**统一契约 / 注册点 / 跨进程总线**（T3-P1，产品层）。 |
| orch/approval_command.py | approval_command —— 审批的**命令式展示面**与总线同步桥（T3-P1 第 2 批）。 |
| orch/approval_identity.py | 审批确认的**申请方来源**单源透传（2026-12-09 DEC-000126 D2 收缩）。 |
| orch/approval_modes.py | 审批模式单源（2026-09-29——`/approval` 命令 + 三端接线）。 |
| orch/approval_pending.py | scope-owned approval service（M1.2c 2026-10-24）。 |
| orch/approval_presenters.py | approval_presenters —— 审批**展示方**的选择单源（P2.5，产品层）。 |
| orch/approval_relay.py | approval_relay —— 跨 agent / 跨会话的审批转交与作答（T3-P2，产品层）。 |
| orch/assembly.py | 会话装配服务（2026-08-04——编排服务化：统一编排层）。 |
| orch/auto_title.py | 会话自动命名（S2 2026-09-23——通道 C `title` Spec；2026-10-13 接线根治）。 |
| orch/cache_keeper.py | Prompt Cache 保活（2026-10-21 AUDIT-CACHE-TTL-002）。 |
| orch/capabilities.py | 能力快照与变更通知（A5——2026-09-15 用户定稿）。 |
| orch/channel.py | 渠道契约（Phase 4 2026-10-21）。 |
| orch/checkpoint.py | 检查点与代码回滚——git 快照仓库方案（对齐 Kilo Snapshot 服务，零用户 git 冲突）。 |
| orch/command_args.py | 命令参数候选解析（S3 2026-09-26）——**唯一候选源**。 |
| orch/command_audit.py | 命令审计落盘（**单源**——CLI 与服务面共用，2026-10-17）。 |
| orch/command_completion.py | slash 命令补全 resolver（CLI/API **同一入口**）。 |
| orch/command_visibility.py | 命令展示可见性策略（产品展示投影——2026-12-01 OUT-000566）。 |
| orch/compaction_notice.py | 自动压缩 actual attempt → sys_internal start/end（PLAN-000454 T5）。 |
| orch/completion_view.py | 只读补全数据视图（**不读盘/不改状态**）。 |
| orch/config.py | 产品配置管理——两级来源（2026-10-03 配置来源统一；S3 2026-09-12 自 orch/config.py 迁入产品层）。 |
| orch/config_compose.py | 配置字段组合语义（产品层单点——2026-11-17 OUT-000308）。 |
| orch/config_manager.py | 统一配置管理器（2026-09-30 新建 —— 目标 ③ 内核切片）。 |
| orch/config_write.py | 配置写回（2026-09-30 新建）——**唯一的 TOML 写入口**（路径单一）。 |
| orch/console.py | 终端控制台卫生（产品级共享——终端入口单源：CLI 主入口 / 桌面/服务型入口）。 |
| orch/continuation.py | 会话内「回合间续跑」的**统一入口**（2026-10-11 用户裁定）。 |
| orch/cost_presenter.py | 公共成本 presenter（逐轮/逐 step 文本单源；只格式化，不做计费计算）。 |
| orch/cost_view.py | 产品成本只读派生视图（DEC-000130 成本独立记账；StepCostView 2026-12-13）。 |
| orch/env.py | 产品环境变量加载（A′5 2026-09-12——自 cli/main.py 抽出，CLI 与 Agent 门面共用）。 |
| orch/goal.py | goal —— **会话级目标状态机**（P3，产品层）。 |
| orch/goal_lifecycle.py | goal 生命周期单一入口（F1，2026-11-23）。 |
| orch/goal_projection.py | goal 状态投影（**唯一 writer**：goal.json → user 前缀块）。 |
| orch/hooks_loader.py | Hook 配置级加载器（2026-08-16——A2：配置级 hook 注册通道）。 |
| orch/hot_reload.py | 热重载管理器（2026-08-24 建；2026-11-30 P2b 改为 always-on 配置）。 |
| orch/input_attachment.py | 对话输入附件（T6 / PLAN-000406 §15.8 / ANALYSIS-000013）。 |
| orch/input_history.py | 输入历史产品编排（workspace-scoped；2026-12-06）。 |
| orch/input_queue.py | 当前会话输入队列（批4 2026-09-22——产品/服务面；PLAN-000417：会话拥有队列，切换关闭旧队列/新会话新空队列；不进 core 六件事）。 |
| orch/instructions.py | 指令加载与文件监视——Kilo SystemContext 同构实现（更省 token 版本）。 |
| orch/internal_events.py | 内部事件通道（**用户可见、模型不可见**——2026-10-17）。 |
| orch/model_presentation.py | 模型展示投影（产品展示层——只消费 ModelDescriptor）。 |
| orch/model_state.py | 模型派生状态的**单点解析与应用**（2026-10-20 装配链审计 · S1）。 |
| orch/paths.py | 产品路径约定（单源——平台零约定：S3 2026-09-12）。 |
| orch/reload.py | 工作区切换（重装配 + 新会话）——序列单源（2026-10-15）。 |
| orch/restore.py | 会话恢复单源（2026-09-14——"产品级单入口"）。 |
| orch/revert.py | 回滚/撤销引擎——**event_id / seq 单坐标**（0.44.4 T4）。 |
| orch/reviewer.py | 审批 reviewer 决策器（产品——**通道 C `reviewer` Spec**；批 S1 迁移 2026-09-23）。 |
| orch/roles.py | 存储 role 词表（**产品自持**——2026-10-17）。 |
| orch/sandbox_policy.py | 沙箱失败策略（产品层单点——2026-09-18 批 A 硬化）。 |
| orch/session_branch.py | 会话时间线分支领域服务（唯一 fork/revert/undo 语义入口）。 |
| orch/session_service.py | 会话领域服务（**非生命周期**——`/sessions list\|show\|rename\|copy\|delete` 业务单源）。 |
| orch/session_store.py | 会话存储装配（**构造单源**）+ 会话旁路产物名册（**生命周期单源**）。 |
| orch/session_view_service.py | 只读会话查看服务（product:session_view 的领域层，PLAN-000531）。 |
| orch/subagent_backend.py | 产品子代理 backend / 名单服务（阶段2·唯一产品实现）。 |
| orch/system_notice.py | 系统通知标记（**单源**——2026-10-14 用户裁定）。 |
| orch/template.py | 统一模板占位符（H1 2026-09-25）——**唯一 render 入口**。 |
| orch/tool_risk.py | 工具风险行（单源）——ToolDef 元数据 → 人可读风险描述。 |
| orch/tools_loader.py | 用户工具配置级加载器（2026-08-18 v2——tool.toml 目录包方案）。 |
| orch/transcript_view.py | 中性 transcript → 展示消息（Phase B 2026-10-23）。 |
| orch/turn_boundary.py | 回合边界刷新（`detach` 语义配套）——**单源**（2026-10-13）。 |
| orch/workspace_service.py | 工作区领域服务（`/workspace` 业务单源——登记/解析/树/信任状态）。 |
| orch/workspaces.py | 工作区信任清单（`deeparche.toml` `[workspace]` 键控条目——**配置即声明**）。 |
| process/auth.py | process auth 管理面（DEC-000126 D1：bootstrap/config_admin/auth）。 |
| process/channel_runtime.py | process 侧渠道 runtime 初始化注入与工具生命周期（E5）。 |
| process/channel_tools.py | 渠道工具 pack 生命周期（process 所有——DEC-000126 D4 / DEC-000127 N2）。 |
| process/config_env.py | process config/env 管理面（DEC-000126 D1：bootstrap/config_admin/auth）。 |
| process/launch_host.py | 产品进程组合根：`launch_host(options, registry=...)`。 |
| process/lifecycle.py | 渠道宿主生命周期与终端中断适配（product.process 内部状态机）。 |
| process/options.py | 渠道宿主启动选项（product.process 中性值对象——不依赖 argparse/CLI 命名空间）。 |
| tools/_state.py | 工具状态存储策略（**工具自持** —— 完整落盘策略，供同层工具共享）。 |
| tools/capability_set.py | scoped registry 构建（0.50.0 Phase 3——DEC-000099 D19/D20a/D26）。 |
| tools/hot_reload_tool.py | 热重载工具（product:hot_reload pack）与 `/reload` 全局命令（2026-12-02 P4）。 |
| tools/namespace.py | 工具命名空间与注册计划（0.44.0 D）。 |
| tools/policy.py | 工具面策略（0.50.0——`[tools.policy]` 六字段的唯一实现）。 |
| tools/registry.py | 产品工具管理器/注册器（S3 2026-09-12——平台零约定 + 产品默认接线）。 |
| tools/session_view_tool.py | `session_view` 产品工具（product:session_view pack）。 |

</details>

<details open><summary>🛠️ <b>scripts/</b> —— 工具脚本（检查器/生成器/基准——零运行路径）（39 模块）</summary>

| 模块 | 功能 |
|------|------|
| bench_session_io.py | — |
| benchmark.py | 微基准（B2 2026-09-12——底座性能回归基线）。 |
| build_dists.py | — |
| capability_surface.py | — |
| check_cache_epoch.py | — |
| check_capability_matrix.py | — |
| check_command_completion.py | 命令补全体系 —— **端到端检查**（P0-1，2026-10-12）。 |
| check_dependencies.py | — |
| check_dist_manifest.py | — |
| check_doc_drift.py | — |
| check_face_residue.py | — |
| check_feature_tree.py | — |
| check_lint.py | — |
| check_model_state_single_source.py | — |
| check_python_syntax.py | check_python_syntax —— 解释器契约 + 全量语法闸门（2026-10-09）。 |
| check_retired_symbols.py | — |
| check_scratch_isolation.py | — |
| check_single_source.py | — |
| check_spawn_no_window.py | — |
| check_temp_dir_source.py | — |
| check_terminology.py | 术语/语义一致性检查——防止双名称与**语义漂移**导致维护性崩塌。 |
| check_test_ownership.py | — |
| check_tests_hermetic.py | — |
| check_transcript_paths.py | — |
| check_workdir_source.py | — |
| cli_interactive_check.py | — |
| contracts_snapshot_lib.py | 公共 API 契约快照构建（Phase 0 2026-10-21）。 |
| eval_basic.py | — |
| gen_contracts_snapshot.py | — |
| gen_feature_tree.py | — |
| manual_session_lock_check.py | — |
| probe_multimodal.py | — |
| public_snapshot_check.py | — |
| run_all_tests.py | — |
| scratch.py | — |
| scratch_run.py | — |
| smoke_api.py | — |
| stress_session.py | — |
| tool_conflicts.py | — |

</details>

### 接入点总览

#### 业务命令（api CommandRegistry——29 个）

| 命令 | 说明 |
|------|------|
| `/agent` | 切换智能体预设 |
| `/approval` | 审批两轴：status \| mode &lt;full\|reviewer\|manual\|status\|reset&gt;（谁判）\| presenter &lt;auto\|local\|bus\|status\|reset&gt;（怎么问） |
| `/auth` | API 密钥快速配置指引：guide\|status\|reauth &lt;id&gt;\|reconfigure &lt;id&gt;\|help（只读；真实写入用 deeparche config auth） |
| `/cancel` | 中断当前回合（与 Ctrl+C 同源） |
| `/cd` | /cd &lt;路径&gt;：切换工作目录（未登记目录需先 /workspace add） |
| `/checkpoint` | 记录代码检查点（git 快照仓库） |
| `/checkpoints` | 列出全部检查点 |
| `/cleanup` | 上下文清理：status [--ids] \| preview &lt;media\|tool_results\|all&gt; &lt;before_current\|older_than:N（示例 older_than:12）&gt; \| apply ... \| restore &lt;op-id&gt;（只改模型请求投影，不改 EventLog 原文；能力含 reasoning，可用类别以 [context.cleanup].manual_categories 为准，all = 当前手动类别） |
| `/compact` | 立即压缩上下文 |
| `/config` | 显示当前配置（list/show/set/unset/backups [--ids] [--limit N] [--cursor C]/restore；flag：--file deeparche\|permissions；list packages = 包目录/来源/状态；restore 备份不存在 = 用户错误） |
| `/cost` | 显示成本统计 |
| `/cost-display` | 成本显示开关：/cost-display [on\|off\|status]（无参 = 切换） |
| `/decide` | 审批作答：/decide &lt;id&gt; allow\|deny\|remember [--as &lt;agent-id&gt;] |
| `/diff` | 查看最近变更 diff（git unified diff） |
| `/help` | 列出全部命令（注册表单源）；/help &lt;命令&gt; 看单条详情与参数候选 |
| `/max-turns` | 设置本会话最大轮次 &lt;N&gt;（0 = 不限制；常用 0/10/20/50/100） |
| `/model` | 切换模型 |
| `/name` | 给当前会话命名：/name &lt;名称&gt;（指定会话用 /sessions rename；名称可任意，含空格请加引号） |
| `/new` | 开始新对话（原会话保留，上下文重置） |
| `/pending` | 列出待批审批（跨进程总线）；/pending [&lt;id&gt; \| --ids] |
| `/provider` | 切换供应商 |
| `/pwd` | 显示生效工作目录 + 命中的工作区 |
| `/reload` | 触发一次工具面热重载（/reload [tools\|mcp]；全局 always-on，不随 product:hot_reload 策略消失） |
| `/sandbox` | 沙箱：status（状态）\| mode &lt;auto\|docker\|subprocess\|passthrough\|capability_guard&gt;（切换并写回 [sandbox].mode） |
| `/save` | 保存会话 |
| `/sessions` | 会话：list [main\|subagent\|all] [--limit N] [--cursor C] [--tree\|--flat] [--ids] \| resume &lt;main\|subagent\|all&gt; [&lt;完整id&gt;] [--detach\|--promote] \| show &lt;完整id&gt; [--limit N] \| rename &lt;完整id&gt; &lt;名称&gt; \| tag &lt;完整id&gt; &lt;main\|subagent&gt; \| copy [&lt;完整id&gt;] --to &lt;工作区&gt; [--move] \| delete &lt;完整id&gt; \| fork [event &lt;user_event_id&gt;] \| revert status \| undo [n\|all] \| revert &lt;context\|both\|files&gt; event &lt;user_event_id&gt; \| revert &lt;context\|both\|files&gt; turn &lt;n&gt; \| revert &lt;context\|both\|files&gt; checkpoint &lt;label&gt;（event=user turn start；checkpoint=保存点；n 常用 1/2/3/4/5；all=全部；scope 必填且在最前） |
| `/thinking` | 切换思考深度（无参循环/带参指定） |
| `/verbose` | 明细显示开关：/verbose [on\|off\|status]（无参 = 切换） |
| `/workspace` | 工作区登记（tree/list [--ids] [--limit N] [--cursor C]/add [路径]/remove/use/rename；add 缺省 = 当前工作目录） |

#### 模型可见工具（builtin 注册面——32 个）

> subagent 工具族（subagent/subagent_wait/subagent_status/subagent_cancel/subagent_session/subagent_list/subagent_cancel_all——2026-08-19 管理工具集完备）经展示层回调注入；MCP 工具（mcp__{name}__{tool}）随配置动态。

| 工具 | 说明 |
|------|------|
| `code_index` | 语义检索工作区代码：index 建立/更新向量索引，query 按语义相似度返回相关代码位置（path:行区间 + score），status 查看索引状态，reset 删除本工具索引。需在 deeparche.toml 配置 [tools.code_index]（embedding 接口与模型）。 |
| `config_info` | DeepArche 配置说明书。只读参考：不读取用户当前配置，不写文件。何时使用：用户问某功能“怎么配置”、某节/键是什么意思、需要唯一示例源中的可粘贴 TOML 片段、查看包目录（topic=packages）或 /tools 包状态（topic=tools），或需要扩展契约（topic=extend）。何时不要使用：查询当前生效值用 /config show\|list；修改配置用 /conf… |
| `edit` | 编辑文件。用 new_string 替换 old_string（精确匹配，且必须唯一）；匹配按 LF 语义（CRLF 文件同样可用），写回**保持原文件的编码与换行风格**。未命中时返回最相近的行与相似度（**仅提示**，不会自动改动文件）；多匹配时回出现行号；成功后附带变更行摘要（无需再读一遍确认）。 |
| `feishu_send` | 经飞书应用机器人或自定义机器人发送出站通知：文本/Markdown/post/卡片、命名 target、reply/thread/mentions。 |
| `feishu_send_media` | 经飞书发送本地图片/文件/音频/视频（视频原生 media 消息；可选 cover_path 作为视频封面）；路径只能是 work_dir 内本地文件，不接受 URL。若提供 text，会先单独发送一条文本，再发送媒体；每个媒体条目各发一条消息（消息数 = (text?1:0) + 媒体条目数）。 |
| `feishu_targets` | 列出飞书 enabled 命名目标（name/kind/label/tags/default）。 |
| `glob` | 文件名模式匹配（内置 glob）。支持 **/*.py、src/**/*.ts、*.{ts,tsx} 等模式（{a,b} 花括号展开；不支持逗号分隔多模式——逗号是合法文件名字符）；返回匹配文件路径（**稳定排序**），默认上限 2000 条（max_results；0=不限）。默认遵守工作区 ignore 文件并跳过 .git/node_modules 等目录；需要连同被忽略的文件一起找时传… |
| `goal_done` | **结项**本会话目标（此后不再有「待唤醒」语义；可再建新目标）。**目标被用户锁定时**：不结项，而是**降级为暂停**（把决定权交回用户）。 |
| `goal_pause` | **暂停**本会话目标（此后不记回合；继续需唤醒）。 |
| `goal_resume` | **唤醒**本会话目标（仅对暂停态有效）。因轮次/成本越界自动暂停的目标**需用户加预算**（`/goal resume --rounds +N/--cost +M`）——本工具不接受预算，避免模型自行放宽上限。 |
| `goal_set` | 建立**本会话的目标**（状态机；同一时刻仅 1 个活跃目标）。预算可选：**只能传收紧值**（≤ 配置 `[tools.goal]` 上限；超过即拒绝；配置为 0 时该键**无上限**，可传任意值）——放宽预算请由用户 `/goal set --rounds/--cost`。状态属**本会话**（随会话保存：`/sessions resume` 恢复、`/sessions fork` 复制；`… |
| `goal_status` | 查看**本会话目标**当前状态（状态/预算/已用轮次与成本/连续无进展/最近唤醒记录；越界时给出续跑指引）。 |
| `goal_update` | **修改**本会话目标正文（实现过程微调）。**锁定态 ⇒ 拒绝**（用户 `/goal lock` 之后，模型不得修改/变更/关闭目标；**暂停与继续推进不受限**）。只能改正文——**预算属用户**（本工具不接受预算参数）。 |
| `grep` | 内容搜索（内置正则，任何环境可用）。递归搜索目录内文件，支持 include/exclude 过滤（如 *.py、*.{ts,tsx}）。命中行格式 文件:行号:内容，上下文行格式 文件-行号-内容，块间以 -- 分隔；结果按路径与行号**稳定排序**。multiline=true 跨行匹配（如整块标签/结构）；literal=true 按字面量搜索（免手工转义）。需要看命中附近代码时直接用 b… |
| `hot_reload` | 触发一次**工具面热重载**（源：tools = 用户工具 / 当前智能体工具 / 渠道工具根；mcp = 全局 + 当前智能体 MCP）——重新读取磁盘并应用，**无需重启进程**。无源时明确返回 no sources。源集合由 `[tools] hot_reload_sources_mode`（extend\|replace）与 `hot_reload_sources`（tools\|mcp）决… |
| `memory` | 结构化记忆（scope=session/project/global）：search 检索 / read 读取 / save 保存 / forget 删除 / list 列出；条目含 type（小写自由字符串，缺省 fact）、title、description、body——主动记录/回查事实，不自动注入上下文；list 默认 all、可按 type 过滤并用 limit/offset 分页（有… |
| `memory_docs` | 只读 Markdown 文档记忆（scope=project/global，各 scope 的 documents/ 根）：search 检索 / read 读取根相对 .md/.markdown 文本；文档由 file 工具维护，主动调用、不自动注入上下文；search 缺省 all，read 必须显式单一 scope |
| `process_output` | 读取常驻进程日志尾部（默认 200 行，最多 2000 行；只返回尾部以避免输出撑爆上下文）。 |
| `process_start` | 启动常驻进程（开发服务器、监听端口、watch、长任务）。返回 id/pid/log 路径；用 process_status / process_output / process_stop 管理。**不要**用 shell_execute 的 Start-Process / nohup / &amp; 启动常驻进程——前台命令结束会清理后代。 |
| `process_status` | 查询常驻进程状态；省略 id 列出当前工作区全部进程。active&gt;0 表示直接进程已退出但仍有后代存活，可用 process_stop 清理。 |
| `process_stop` | 停止常驻进程及其后代（Job Object / 进程组；有界回收）。已退出的进程也可调用，用于清理残留后代。 |
| `read` | 读取文件或目录。文件：支持 offset/limit 分页（默认 500 行；limit&lt;=0 = 全部行），每行带**行号前缀**（line_numbers 默认 true；行号仅供定位，**不要**写进 edit 的 old_string）；页脚给出总行数、续读 offset 与编码/换行/大小事实。文本按**原文件编码**解码（UTF-8 家族；其它编码需在 [tools.file] te… |
| `repo_map` | Scan the project and return a multi-language code symbol map (Python/JavaScript/TypeScript/Go/Rust/Java/C/C++/C#/Ruby/PHP; classes, functions, methods, types ranked by importance) to understand proje… |
| `session_view` | 只读查看会话：不写盘、不打开 runtime、不订阅 live。action=list_workspaces 列出当前 scope 允许的工作区（仅 action/limit/cursor）；action=list_sessions 列出目标工作区全部当前格式会话（仅 action/workspace/limit/cursor）；action=read 读取目标会话的可见投影（action/wo… |
| `shell_execute` | 执行 shell 命令（平台 shell），返回 stdout + stderr。文件读写/搜索优先用专用工具（read/write/edit、repo_map），内容搜索用 rg（三端互通）勿用 grep；目录树用 Get-ChildItem -Recurse 勿用 tree；不确定命令用法或推荐命令时先调用 shell_manual 阅读手册。 |
| `shell_manual` | Shell 操作手册（按需阅读）：三端互通命令优先（rg/fd/jq），PowerShell/cmd/Unix 语法要点与命令对照表。不确定命令用法或想确认推荐命令时调用。 |
| `todo` | 任务清单跟踪：add 添加 / update 更新状态 / edit 改描述 / delete 删除 / list 列出（可过滤）——状态 pending/in_progress/completed/cancelled；用于多步骤任务分解与进度跟踪 |
| `tools_audit` | **harness 工具审计**：列出当前 工具面/命令面 与各工具声明的能力（只读/写本地/网络/执行、作用域、风险等级），供用户核对「引入了什么、能做什么、风险多高」。只读；top/offset 分页。 |
| `webfetch` | 只读抓取 URL（http/https；仅 GET/HEAD）。支持 headers/API-key header；format=text\|markdown\|raw；返回状态码/最终 URL/content-type/charset/title。超预算自动落盘（返回预览+路径）。 |
| `webfetch_mutate` | 对 URL 执行有副作用的 HTTP 方法（POST/PUT/PATCH/DELETE）。高风险、需审批；支持 headers/body/API-key header；不跟随重定向、不自动重试；不托管 cookie/session/OAuth。 |
| `workspace_scaffold` | 创建新的 DeepArche 项目/Agent 工作区骨架。仅在用户明确要求新建工作区，或已批准创建计划后调用。模式：library（可运行的最小项目）、vendor（复制运行时代码，深度定制）、docs_only（只生成说明）。不要用于：配置问答、修改已有项目、添加单个工具/Skill、只是讨论架构或方案。副作用：写入 path/name 目录（path 缺省=装配期 work_dir；相对… |
| `write` | 写入文件（覆盖已有内容）。覆盖时**保持原文件的编码与换行风格**（原文件编码无法识别 ⇒ 拒绝覆盖，不损坏原文）；新建文件为 UTF-8 + LF。 |

#### CLI 参数（--xxx——16 个）

| 参数 | 说明 |
|------|------|
| `--version` | 显示版本并退出 |
| `--task` | 执行任务步骤后退出（可重复——与 --exec 按 argv 顺序全部执行） |
| `--exec` | 启动即执行命令（可重复——按 argv 顺序执行；与交互输入 /xxx 同一命令注册表、同 handler；可与 --task 混排按序执行；示例 --exec "/sessions resume all &lt;id&gt;"、--exec "/c… |
| `--session` | 启动前恢复精确会话 ID，再进入 REPL/--task/--exec |
| `--supervise` | P6.2 本地 supervisor：托管 --task 或 --exec "/sessions resume &lt;main\|subagent\|all&gt; &lt;id&gt;" 子进程，崩溃/挂起后按预算重启（不自动重放任务；调参见 [supervis… |
| `--work-dir` | 工作目录（缺省 = 当前配置源 [workspace].default；无 default 则当前目录）。与运行时 /cd 同源（resolve_work_dir 单源，见 product/orch/config.py） |
| `--allow-workdir` | 显式授权未登记的启动工作目录（本次启动生效——记入审计日志）。语义：'我确认允许 harness 操作该目录'；路径须与实际工作目录一致（防复制粘贴误授权其他目录） |
| `--image` | 图片附件（可多次；本地文件自动 base64，URL 直传） |
| `--audio` | 音频附件（可多次；本地文件自动 base64，URL 直传） |
| `--video` | 视频附件（可多次；本地文件自动 base64，URL 直传） |
| `--channel` | 启动渠道（缺省 cli；可选值由当前工作区 enabled 渠道动态给出） |
| `--allow-shadow` | 仅与 config init --target local 搭配：非交互确认创建 local 并遮蔽 user（交互模式优先询问 y/N） |
| `--provider` | 指定 provider id（配合 --reauth/--reconfigure） |
| `--reauth` | 只轮换 .env 凭证，不改 TOML 定义 |
| `--reconfigure` | 显式修改 provider 定义并写 .env |
| `--target` | config init/auth 的写入层：local=.deeparche / user=~/.deeparche；auth 要求所选层已存在（先 config init）；init --target local 可在 user 唯一来… |

#### 配置键（deeparche.example.toml——权威基准；来源唯一：本地级 > 用户级）

```
[agent]
    provider = mimo
[models]
    [models.*]
        thinking = True
        thinking_effort = high
        thinking_efforts = [...]（5 项）
        max_output_tokens = 131072
        context_window = 1048576
    [models.mimo-v2.6-pro]
        thinking_effort = high
        thinking_efforts = [...]（3 项）
        modalities = [...]（4 项）
        video_fps = 2.0
        video_resolution = default
        context_window = 1048576
        max_output_tokens = 131072
    [models.mimo-v2.6-flash]
        thinking_effort = medium
        thinking_efforts = [...]（3 项）
        modalities = [...]（4 项）
        video_fps = 2.0
        video_resolution = default
        context_window = 1048576
        max_output_tokens = 131072
    [models.mimo-v2.6-pro-ultraspeed]
        thinking_effort = high
        thinking_efforts = [...]（3 项）
        modalities = [...]（4 项）
        video_fps = 2.0
        video_resolution = default
        context_window = 1048576
        max_output_tokens = 131072
    [models.deepseek-v4-pro]
        thinking_effort = max
        thinking_efforts = [...]（4 项）
        max_output_tokens = 393216
        context_window = 1048576
    [models.deepseek-flash]
        thinking_effort = low
        thinking_efforts = [...]（4 项）
        max_output_tokens = 393216
        context_window = 1048576
        modalities = [...]（2 项）
    [models.deepseek-v4.1-flash]
        thinking_effort = low
        thinking_efforts = [...]（4 项）
        max_output_tokens = 393216
        context_window = 1048576
        modalities = [...]（2 项）
    [models.opendesign/mimo-v2.6-pro]
        inherits = mimo-v2.6-pro
        modalities = [...]（3 项）
    [models.opendesign/mimo-v2.6-flash]
        inherits = mimo-v2.6-flash
        modalities = [...]（3 项）
    [models.deepseek-v4.1-flash-eco]
        inherits = deepseek-v4.1-flash
[providers]
    [providers.mimo]
        name = MiMo
        base_url = https://api.xiaomimimo.com
        api_key = ${MIMO_API_KEY}
        protocol = compatible
        [providers.mimo.pricing]
            mimo-v2.6-pro = mimo-pro
            mimo-v2.6-flash = mimo-flash
            mimo-v2.6-pro-ultraspeed = mimo-ultraspeed
        models = [...]（3 项）
        default_model = mimo-v2.6-flash
    [providers.deepseek]
        name = DeepSeek
        base_url = https://api.deepseek.com
        api_key = ${DEEPSEEK_API_KEY}
        protocol = compatible
        [providers.deepseek.pricing]
            deepseek-v4-pro = deepseek-pro
            deepseek-flash = deepseek-flash
        models = [...]（2 项）
        default_model = deepseek-flash
    [providers.opencode-go]
        name = OpenCode-Go
        base_url = https://opencode.ai/zen/go
        api_key = ${OPENCODE_GO_API_KEY}
        protocol = compatible
        [providers.opencode-go.pricing]
            deepseek-v4-pro = deepseek-pro
            deepseek-v4.1-flash = deepseek-flash
            mimo-v2.6-pro = mimo-pro
            mimo-v2.6-flash = mimo-flash
        models = [...]（4 项）
        default_model = mimo-v2.6-flash
        [providers.opencode-go.headers]
            x-opencode-session = ${MY_SESSION_TOKEN}-{affinity_key}
    [providers.commandcode-gota]
        name = CommandCode-Gota
        base_url = https://api.commandcode.ai/provider
        api_key = ${COMMANDCODE_GOTA_API_KEY}
        protocol = compatible
        [providers.commandcode-gota.pricing]
            deepseek/deepseek-v4-pro = deepseek-pro
            deepseek/deepseek-v4.1-flash = deepseek-flash
            xiaomi/mimo-v2.6-pro = mimo-pro
            xiaomi/mimo-v2.6-flash = mimo-flash
        models = [...]（4 项）
        default_model = deepseek/deepseek-v4.1-flash
        [providers.commandcode-gota.headers]
            CommandCode-Session-Id = {affinity_key}
    [providers.opendesign-go]
        name = OpenDesign-Go
        base_url = https://amr-link.open-design.ai/v1
        api_key = ${OPENDESIGN_GO_API_KEY}
        protocol = compatible
        [providers.opendesign-go.pricing]
            deepseek-v4-pro = deepseek-pro
            deepseek-v4.1-flash = deepseek-flash-0_5
            deepseek-v4.1-flash-eco = deepseek-flash-0_25
            mimo-v2.6-pro = mimo-pro
            mimo-v2.6-flash = mimo-flash
        models = [...]（5 项）
        default_model = deepseek-v4.1-flash
        [providers.opendesign-go.model_map]
            mimo-v2.6-pro = opendesign/mimo-v2.6-pro
            mimo-v2.6-flash = opendesign/mimo-v2.6-flash
[input]
    [input.attachments]
[context]
    [context.cleanup]
[compaction]
[snapshot]
[cost]
    [cost.presets]
        [cost.presets.mimo-pro]
            input_price = 3.0
            cache_read_price = 0.025
            output_price = 6.0
            reasoning_price = 6.0
            symbol = ¥
        [cost.presets.mimo-flash]
            input_price = 1.0
            cache_read_price = 0.02
            output_price = 2.0
            reasoning_price = 2.0
            symbol = ¥
        [cost.presets.mimo-ultraspeed]
            input_price = 30.0
            cache_read_price = 0.25
            output_price = 60.0
            reasoning_price = 60.0
            symbol = ¥
        [cost.presets.mimo-batch-pro]
            input_price = 1.5
            cache_read_price = 0.0125
            output_price = 3.0
            reasoning_price = 3.0
            symbol = ¥
        [cost.presets.mimo-batch-flash]
            input_price = 0.5
            cache_read_price = 0.01
            output_price = 1.0
            reasoning_price = 1.0
            symbol = ¥
        [cost.presets.deepseek-pro]
            input_price = 4.5
            cache_read_price = 0.15
            output_price = 13.5
            reasoning_price = 13.5
            symbol = ¥
            offset = +08:00
            overrides = [...]（2 项）
        [cost.presets.deepseek-flash]
            input_price = 1.0
            cache_read_price = 0.02
            output_price = 4.0
            reasoning_price = 4.0
            symbol = ¥
            offset = +08:00
            overrides = [...]（2 项）
        [cost.presets.deepseek-flash-0_5]
            input_price = 1.0
            cache_read_price = 0.02
            output_price = 4.0
            reasoning_price = 4.0
            symbol = ¥
            offset = +08:00
        [cost.presets.deepseek-flash-0_25]
            input_price = 0.5
            cache_read_price = 0.01
            output_price = 2.0
            reasoning_price = 2.0
            symbol = ¥
            offset = +08:00
        [cost.presets.free]
            input_price = 0
            cache_read_price = 0
            output_price = 0
            reasoning_price = 0
            symbol = ¥
[display]
    verbose = False
    event_page_size = 100
    event_page_cache_pages = 3
    [display.commands]
[cache]
[state_watch]
[tools]
    paths = [...]（0 项）
    [tools.policy]
    [tools.file]
        skip_dirs = [...]（0 项）
        skip_files = [...]（0 项）
        readonly_paths = [...]（0 项）
        ignore_files = [...]（2 项）
    [tools.media]
        media_exts = [...]（0 项）
    [tools.goal]
    [tools.session_view]
    [tools.webfetch]
    [tools.websearch]
    [tools.repo_map]
    [tools.shell]
    [tools.model_info]
    [tools.todo]
    [tools.memory]
    [tools.persistent]
    [tools.skill]
    [tools.subagent]
    [tools.mcp]
[prompts]
[hooks]
[sandbox]
    mode = auto
[model_calls]
```

#### 环境变量（DACH_*——派生定制）

| 变量 | 说明 | 定义处 |
|------|------|--------|
| `DACH_CONFIG_FILE` | 两级 toml 文件名覆盖（默认 deeparche.toml；须为系统环境变量） | product/orch/config.py |
| `DACH_LOCAL_DIR` | 本地级配置目录名覆盖（默认 .deeparche；须为系统环境变量） | product/orch/config.py |
| `DACH_STRICT_INVARIANTS` | 不变量双态开关（=1 时 fail-fast 抛错；默认 warn） | core/invariants.py |

#### 公开 API（deeparche/__init__.py 显式导出——93 个符号）

| 符号 | 来源模块 |
|--------|----------|
| `Agent` | product.agent |
| `AgentComponents` | orch.bootstrap |
| `AgentHook` | core.hooks |
| `AgentLoop` | core.loop |
| `AssemblyConfig` | product.orch.assembly |
| `BackgroundOperationToken` | core.context |
| `BuildConfig` | orch.bootstrap |
| `CapabilitySandboxRunner` | core.sandbox |
| `CommandContext` | product.api.commands |
| `CommandDef` | core.tools |
| `CompactionPolicy` | core.compaction |
| `ContextManager` | core.context |
| `CostTracker` | llm.pricing |
| `DEFAULT_RESULT_TRUNCATE_CHARS` | core.tools |
| `DisplayEvent` | orch.service |
| `EnvDetailsFilter` | core.filters |
| `EnvironmentSnapshot` | orch.session |
| `FallbackLLM` | llm.fallback |
| `FileSessionStore` | orch.session |
| `HookContext` | core.hooks |
| `LLMClient` | llm.client |
| `LLMSummarizer` | core.compaction |
| `MCPManager` | builtin.mcp |
| `MCPServerConfig` | builtin.mcp |
| `ModelPricing` | llm.pricing |
| `OutputHistory` | product.cli.history |
| `Part` | core.types |
| `ProductRuntime` | product.api.runtime |
| `ProtocolAdapter` | llm.adapter |
| `Resource` | core.permission |
| `Rule` | core.permission |
| `RuntimeConfig` | product.orch.config |
| `SESSIONS_DIR` | product.orch.paths |
| `SandboxRequest` | core.sandbox |
| `SandboxResult` | core.sandbox |
| `SandboxRunner` | core.sandbox |
| `Session` | orch.session |
| `SessionConfig` | product.orch.config |
| `SessionLog` | orch.log |
| `SessionMutationBusy` | core.context |
| `SessionMutationError` | core.context |
| `SessionOverrides` | product.orch.config |
| `SessionRuntime` | orch.runtime |
| `SessionStore` | orch.session |
| `SessionWriteFence` | core.context |
| `SessionWriteFenced` | core.context |
| `SkillInfo` | builtin.skills |
| `SkillManager` | builtin.skills |
| `StreamEvent` | core.types |
| `StreamSession` | orch.service |
| `SubprocessSandbox` | core.sandbox |
| `TRUNCATE_SUFFIX` | core.tools |
| `TYPE_COMPACTION` | orch.service |
| `TYPE_CONFIRM_REQUEST` | orch.service |
| `TYPE_DONE` | orch.service |
| `TYPE_ERROR` | orch.service |
| `TYPE_REASONING` | orch.service |
| `TYPE_REASONING_END` | orch.service |
| `TYPE_STEP_READY` | orch.service |
| `TYPE_TEXT` | orch.service |
| `TYPE_TOOL_CALL` | orch.service |
| `TYPE_TOOL_RESULT` | orch.service |
| `TYPE_WARN` | orch.service |
| `ThinkingConfig` | llm.adapter |
| `ToolDef` | core.tools |
| `ToolRegistry` | core.tools |
| `Turn` | core.types |
| `Usage` | core.types |
| `apply_preset` | product.orch.agents |
| `assemble_session` | product.orch.assembly |
| `build_agent` | orch.bootstrap |
| `build_media_parts` | orch.service |
| `build_repo_map_for_project` | builtin.repo_map |
| `create_sandbox` | core.sandbox |
| `default_consume` | orch.runtime |
| `default_safety_checker` | product.orch.approval |
| `discover_presets` | product.orch.agents |
| `escape_markup` | orch.service |
| `finalize_turn` | orch.turn |
| `get_nested` | llm.stream_parser |
| `infer_schema` | core.tools |
| `load_config` | product.orch.config |
| `media_capabilities` | orch.service |
| `parse_compatible_usage` | llm.stream_parser |
| `parse_frontmatter` | builtin.skills |
| `prepare_turn` | orch.turn |
| `register_commands` | product.api.commands |
| `register_product_tools` | product.tools.registry |
| `register_repo_map_tool` | builtin.repo_map |
| `resolve_session_config` | product.orch.config |
| `run_agent_once` | orch.runtime |
| `truncate` | orch.service |
| `truncate_result` | core.tools |

#### 测试套件（242 个——run_all_tests.ps1 一键全量）

- test_adapter_protocol.py
- test_agent_config_merge.py
- test_agent_facade.py
- test_agent_loop.py
- test_agents.py
- test_api.py
- test_api_contract.py
- test_approval.py
- test_approval_api.py
- test_approval_audit_gaps.py
- test_approval_cli_bus.py
- test_approval_command_confirm.py
- test_approval_modes.py
- test_approval_persist.py
- test_approval_presenter.py
- test_approval_relay.py
- test_approval_reviewer.py
- test_approval_reviewer_inherit.py
- test_approval_same_source.py
- test_assembly.py
- test_assembly_registry_complete.py
- test_auto_title.py
- test_background.py
- test_background_cancel.py
- test_branch_write_fence.py
- test_call_lease.py
- test_capabilities.py
- test_capability_surface_manifest.py
- test_channels.py
- test_checkpoint_perf.py
- test_cli_channel.py
- test_cli_config_workspace.py
- test_cli_confirm_bus.py
- test_cli_integration.py
- test_cli_process.py
- test_cli_queue_wiring.py
- test_cli_surface_baseline.py
- test_cli_turn_media.py
- test_code_index_pack.py
- test_command_args.py
- test_command_contract.py
- test_command_visibility.py
- test_commands_side_effects.py
- test_compaction.py
- test_compaction_attempt_observer.py
- test_compaction_checkpoint_guard.py
- test_compaction_internal_notice.py
- test_compaction_long_session.py
- test_compaction_recovery_display.py
- test_completer.py
- test_config_authority.py
- test_config_command_dispatch.py
- test_config_info.py
- test_config_info_hints.py
- test_config_info_pack.py
- test_config_layers.py
- test_config_loader_unification.py
- test_config_manager.py
- test_config_sync.py
- test_config_write.py
- test_context_cache_p0.py
- test_context_cleanup.py
- test_context_window_contract.py
- test_context_write_fence.py
- test_cost_ledger_resume.py
- test_custom_tool_registration.py
- test_cwd_command.py
- test_discriminator.py
- test_display_page_budget.py
- test_display_page_contract.py
- test_display_public_contract.py
- test_display_turn_pair_budget_contract.py
- test_display_unit_integrity.py
- test_dist_manifest_guard.py
- test_doc_drift_guard.py
- test_event_journal_recovery.py
- test_event_page_contract.py
- test_event_page_index_incremental.py
- test_example_config_hygiene.py
- test_examples_smoke.py
- test_extend_contract_doc.py
- test_external_access.py
- test_face_residue_guard.py
- test_fallback.py
- test_feature_tree.py
- test_features_extra.py
- test_feishu_client.py
- test_feishu_notify_pack.py
- test_feishu_pairing.py
- test_file_atomic.py
- test_file_fidelity.py
- test_file_tools.py
- test_file_tools_enhanced.py
- test_functionality.py
- test_goal_pack.py
- test_goal_state.py
- test_golden_trace.py
- test_harness_host.py
- test_harness_service.py
- test_harness_session_handles.py
- test_harness_state.py
- test_harness_state_watch.py
- test_history_page_api.py
- test_hooks_loader.py
- test_hot_reload.py
- test_ignore_rules.py
- test_import_isolation.py
- test_imports.py
- test_inheritance_live.py
- test_input_attachment.py
- test_input_history.py
- test_input_queue.py
- test_instruction_lifecycle.py
- test_instructions.py
- test_invariants.py
- test_limits_single_source.py
- test_llm_errors.py
- test_llm_sampling.py
- test_loop_timing.py
- test_loop_unit.py
- test_manifest.py
- test_manifest_discover.py
- test_mcp.py
- test_media.py
- test_media_gating.py
- test_memory_docs_tool.py
- test_memory_tool.py
- test_memory_tool_state.py
- test_message_assembly.py
- test_message_roles.py
- test_migration_cli_first_turn.py
- test_migration_parity_harness.py
- test_minimal_subagent.py
- test_model_calls.py
- test_model_calls_follow_switch.py
- test_model_descriptor.py
- test_model_presentation.py
- test_model_state_matrix.py
- test_model_variants.py
- test_output_store.py
- test_ownership_guard.py
- test_pagination_v2_contract.py
- test_pathutil.py
- test_perf_smoke.py
- test_permission.py
- test_permission_guard.py
- test_plan_writer.py
- test_platform_purity.py
- test_pricing.py
- test_process_supervisor.py
- test_process_tools.py
- test_product_api.py
- test_product_hardening.py
- test_product_tools_capability_guard.py
- test_protocols_decision.py
- test_protocols_vector.py
- test_provider_resolve.py
- test_providers.py
- test_public_snapshot_check.py
- test_r5_approval_workdir.py
- test_r5b_approval_visibility.py
- test_rebind_wiring.py
- test_recycle.py
- test_register_contract.py
- test_reload_chain_complete.py
- test_request_cleanup_413.py
- test_restore_plan.py
- test_resume_window.py
- test_revert.py
- test_revert_delta_transaction.py
- test_revert_from_archive.py
- test_run_stream_anchor.py
- test_runtime.py
- test_runtime_commands.py
- test_sandbox.py
- test_scoped_registry_p3.py
- test_service_face_wiring.py
- test_session_branch.py
- test_session_config.py
- test_session_events_store.py
- test_session_lease.py
- test_session_migration.py
- test_session_service.py
- test_session_sidecars.py
- test_session_state.py
- test_session_store_contract.py
- test_session_view.py
- test_sessions_copy.py
- test_shell_dump.py
- test_shell_manual.py
- test_skills_resume.py
- test_sqlite_session_store.py
- test_startup_report.py
- test_subagent.py
- test_subagent_assembly.py
- test_subagent_cancel_flush.py
- test_subagent_child_tools.py
- test_subagent_depends_on.py
- test_subagent_grant.py
- test_subagent_inherit_guard.py
- test_subagent_model_scope.py
- test_subagent_persistence.py
- test_subagent_phase1_roster.py
- test_subagent_phase2_product.py
- test_subagent_phase3_fork_cost.py
- test_subagent_phase4_cleanup_compat.py
- test_subagent_progress.py
- test_subagent_r3r4_corrections.py
- test_subagent_result_structured.py
- test_subagent_steer.py
- test_summarize.py
- test_supervisor.py
- test_task_session_shared_log.py
- test_template.py
- test_terminology_guard.py
- test_thinking_effort.py
- test_timing_notification_contract.py
- test_title_write_fence.py
- test_tool_cancel.py
- test_tool_error_codes.py
- test_tool_host.py
- test_tool_timing.py
- test_tools_loader.py
- test_tools_registry.py
- test_transcript_contract.py
- test_trust_gate.py
- test_turn_timing.py
- test_usage_parsing.py
- test_w02_agent_fields.py
- test_w03_child_workspace.py
- test_webfetch_recall.py
- test_webui_archive.py
- test_workdir_rebind.py
- test_workdir_resolve.py
- test_workdir_source_guard.py
- test_workspace_command.py
- test_workspace_default.py
- test_workspace_scaffold.py
- test_workspace_service.py
- test_workspace_startup_trust.py
- test_workspace_use_rename.py
- test_write_fence_contract.py

### Mermaid（脚本渲染——手工勿改）

**依赖图（每层一色）**：

```mermaid
graph LR
%% 层配色（classDef——每层一色，一眼区分层身份）
  classDef c_core fill:#3b82f6,stroke:#3b82f6,color:#fff,stroke-width:1px
  classDef c_llm fill:#06b6d4,stroke:#06b6d4,color:#fff,stroke-width:1px
  classDef c_orch fill:#22c55e,stroke:#22c55e,color:#fff,stroke-width:1px
  classDef c_builtin fill:#78716c,stroke:#78716c,color:#fff,stroke-width:1px
  classDef c_product fill:#e11d48,stroke:#e11d48,color:#fff,stroke-width:1px
  classDef c_scripts fill:#94a3b8,stroke:#94a3b8,color:#fff,stroke-width:1px
  n_core["🧠 core 内核"]:::c_core --> n_llm["🔌 llm 协议"]:::c_llm
  n_llm --> n_orch["🎛️ orch 编排"]:::c_orch
  n_orch --> n_api["🖥️ api 展示服务"]:::c_api
  n_api --> n_cli["⌨️ cli 命令行"]:::c_cli
  n_core -. 回调注入 .-> n_builtin["🧰 builtin 内置工具"]:::c_builtin
  n_cli -. 同步维护 .-> n_scripts["🛠️ scripts 检查/生成"]:::c_scripts
```

**模块树 mindmap（层→模块两级辐射布局）**：

```mermaid
mindmap
  root((DeepArche 功能实现树))
    core 内核（引擎——零外部依赖）
      approval.py
      atomic.py
      background.py
      call_grant.py
      call_lease.py
      command_grammar.py
      command_surface.py
      compaction.py
      context.py
      environment.py
      errors.py
      event_window.py
      file_lock.py
      filters.py
      hooks.py
      inject_texts.py
      invariants.py
      loop.py
      media.py
      permission.py
      process.py
      provider_error.py
      request_cleanup.py
      sandbox.py
      session_state.py
      state.py
      subagent_result.py
      token_estimate.py
      tool_attempt.py
      tool_host.py
      tool_ipc.py
      tool_timing.py
      tool_worker.py
      tools.py
      turn_token.py
      turn_transaction.py
      types.py
    llm 协议（LLM 适配——只依赖 core）
      adapter.py
      client.py
      constants.py
      fallback.py
      media.py
      pricing.py
      stream_parser.py
      protocols/claude.py
      protocols/common.py
      protocols/compatible.py
      protocols/responses.py
    orch 平台·通用编排（装配/会话/子代理/服务契约——依赖 core+llm，零约定）
      approval.py
      bootstrap.py
      event_journal.py
      log.py
      messages.py
      model_config.py
      model_descriptor.py
      persist.py
      providers.py
      resume.py
      runtime.py
      scope.py
      session.py
      session_assembler.py
      session_journal.py
      session_lock.py
      sqlite_session.py
      stream.py
      subagent.py
      subagent_approval.py
      subagent_background.py
      subagent_config.py
      subagent_models.py
      subagent_sessions.py
      supervisor.py
      title.py
      tool_families.py
      transcript.py
      turn.py
      watcher.py
      service/contract.py
      service/events.py
      service/live_feed.py
      service/media.py
      service/stream.py
    builtin 平台·通用工具（只依赖 core.tools——约定工具归 product/tools）
      _bm25.py
      _memory_search.py
      command_surface.py
      file_io.py
      file_tools.py
      ignore_rules.py
      limits.py
      mcp.py
      memory_docs_tool.py
      memory_tool.py
      minimal_subagent.py
      model_info_tool.py
      output_store.py
      paging.py
      persistent_tool.py
      process_tool.py
      registry.py
      repo_map.py
      shell_manual.py
      shell_tool.py
      skills.py
      subagent_tool.py
      todo_tool.py
      webfetch_tool.py
      websearch_tool.py
    product 产品层（产品编排/服务契约/展示——第一个产品：harness/CLI）
      agent.py
      config_path.py
      api/commands.py
      api/config.py
      api/cost_dto.py
      api/display.py
      api/input_history.py
      api/owner.py
      api/runtime.py
      assets/example_assets.py
      channels/builtin.py
      channels/contract.py
      channels/launcher.py
      channels/registry.py
      cli/__main__.py
      cli/approval_ui.py
      cli/auth.py
      cli/banner.py
      cli/colors.py
      cli/commands.py
      cli/consume.py
      cli/control.py
      cli/display_state.py
      cli/history.py
      cli/input_stack.py
      cli/main.py
      cli/media.py
      cli/picker.py
      cli/renderer.py
      cli/repl.py
      cli/startup.py
      cli/supervise.py
      cli/tasks.py
      harness/bootstrap.py
      harness/cmd_service.py
      harness/contracts.py
      harness/page.py
      harness/service.py
      harness/state_access.py
      harness/state_watch.py
      host/harness_host.py
      manifest/discover.py
      manifest/loader.py
      migrations/registry.py
      migrations/session_storage.py
      orch/agent_config.py
      orch/agents.py
      orch/app.py
      orch/approval.py
      orch/approval_api.py
      orch/approval_command.py
      orch/approval_identity.py
      orch/approval_modes.py
      orch/approval_pending.py
      orch/approval_presenters.py
      orch/approval_relay.py
      orch/assembly.py
      orch/auto_title.py
      orch/cache_keeper.py
      orch/capabilities.py
      orch/channel.py
      orch/checkpoint.py
      orch/command_args.py
      orch/command_audit.py
      orch/command_completion.py
      orch/command_visibility.py
      orch/compaction_notice.py
      orch/completion_view.py
      orch/config.py
      orch/config_compose.py
      orch/config_manager.py
      orch/config_write.py
      orch/console.py
      orch/continuation.py
      orch/cost_presenter.py
      orch/cost_view.py
      orch/env.py
      orch/goal.py
      orch/goal_lifecycle.py
      orch/goal_projection.py
      orch/hooks_loader.py
      orch/hot_reload.py
      orch/input_attachment.py
      orch/input_history.py
      orch/input_queue.py
      orch/instructions.py
      orch/internal_events.py
      orch/model_presentation.py
      orch/model_state.py
      orch/paths.py
      orch/reload.py
      orch/restore.py
      orch/revert.py
      orch/reviewer.py
      orch/roles.py
      orch/sandbox_policy.py
      orch/session_branch.py
      orch/session_service.py
      orch/session_store.py
      orch/session_view_service.py
      orch/subagent_backend.py
      orch/system_notice.py
      orch/template.py
      orch/tool_risk.py
      orch/tools_loader.py
      orch/transcript_view.py
      orch/turn_boundary.py
      orch/workspace_service.py
      orch/workspaces.py
      process/auth.py
      process/channel_runtime.py
      process/channel_tools.py
      process/config_env.py
      process/launch_host.py
      process/lifecycle.py
      process/options.py
      tools/_state.py
      tools/capability_set.py
      tools/hot_reload_tool.py
      tools/namespace.py
      tools/policy.py
      tools/registry.py
      tools/session_view_tool.py
    scripts 工具脚本（检查器/生成器/基准——零运行路径）
      bench_session_io.py
      benchmark.py
      build_dists.py
      capability_surface.py
      check_cache_epoch.py
      check_capability_matrix.py
      check_command_completion.py
      check_dependencies.py
      check_dist_manifest.py
      check_doc_drift.py
      check_face_residue.py
      check_feature_tree.py
      check_lint.py
      check_model_state_single_source.py
      check_python_syntax.py
      check_retired_symbols.py
      check_scratch_isolation.py
      check_single_source.py
      check_spawn_no_window.py
      check_temp_dir_source.py
      check_terminology.py
      check_test_ownership.py
      check_tests_hermetic.py
      check_transcript_paths.py
      check_workdir_source.py
      cli_interactive_check.py
      contracts_snapshot_lib.py
      eval_basic.py
      gen_contracts_snapshot.py
      gen_feature_tree.py
      manual_session_lock_check.py
      probe_multimodal.py
      public_snapshot_check.py
      run_all_tests.py
      scratch.py
      scratch_run.py
      smoke_api.py
      stress_session.py
      tool_conflicts.py
```

<!-- FEATURE-TREE:END -->

## 只读会话视图（PLAN-000451 + PLAN-000523 R1/R2）

`deeparche.product.harness.HarnessService.session.read(SessionRef)` 返回
`SessionReadHandle`（`mode="read_only"`、字段仅 `session_ref` / `mode` /
`live` / `runtime_attached`；无 lease/owner/attachment，不是 writer
`SessionHandle`）。`live` / `runtime_attached` 两布尔字段表达三档能力
（durable `(F,F)` / feed-live `(T,F)` / runtime-live `(T,T)`），不是权限
升级开关：

| 调用 | durable `(F,F)` | feed-live `(T,F)` | runtime-live `(T,T)` |
|---|---|---|---|
| `session.state/show`、`event.snapshot/history/since/detail` | 支持（只读 durable） | 支持（只读 durable，`runtime=None`） | 支持（live runtime 单源） |
| `event.follow(handle, *, after_live_seq=0, include_ephemeral=True)` | `read_only_live_unavailable` | 支持（`LiveEvent` feed 流） | 支持（`LiveEvent` feed 流） |
| runtime-only 读：`startup/capabilities`、`turn.status`、`queue.get/list/list_items`、`approval.list/get`、`config.source/get/list/sections/keys/backups`、`cost.summary/full/report/turns/steps`、`input.storage`、`input_history.list`、`attachment.get`、`event.targets/stream`、`command.candidates`、`session.restore_info/branch_info` | `read_only_live_unavailable`（不伪造 queue/in_flight/approvals，`state.runtime is None`） | `read_only_live_unavailable`（details `feed_only=True`） | 支持（observer 权限） |
| controller-only（`turn.user_activity/boundary`） | `read_only_live_unavailable` | `read_only` | `read_only` |
| mutations（`turn.*` 写/取消、`queue.create/update/remove/clear`、`approval.decide`、`config.set/unset/restore`、`input.attach/drop/cleanup`、`input_history.record/clear`、`attachment.attach/detach/transfer_controller`、`command.execute`、`session.open/resume/save/rename/copy/move/delete/revert_*/fork`、`workspace.use(handle=...)` 等） | `read_only` | `read_only` | `read_only` |
| `session.close(read_handle)` | `read_only` | 关闭自身 feed 订阅并移除登记（不影响 feed/writer/runtime） | 关闭自身订阅并 detach 自身 observer（不影响 writer/runtime/其他 observer） |
| `session.get(read_handle)` | `read_only_unsupported` | `read_only_unsupported` | `read_only_unsupported` |

- **durable 边界**：不自动 open/runtime、不加载工具/模型、不 acquire writer
  lease、不写盘（不刷新/重建 meta 缓存或事件日志/索引）；SQLite 经 WAL 只读
  连接（`mode=ro`）读已提交事务，writer 活跃/未提交不阻塞不可见、提交后增量
  轮询可见、writer 崩溃遗留未提交 WAL 帧不可见；不持/不抢 lease。File 后端
  只读不写盘、依赖已有索引（缺失/损坏 `session_corrupt`，不自动重建），
  不承诺跨进程实时快照一致。
- **cursor/轮询/错误**：`event.since/stream` limit 严格 1..2000；
  `event.history`/`session.show` cursor/limit 拒绝 bool/float/字符串/负数
  （`invalid_argument`）；`event.detail` 缺失 `event_not_found`；每次读取
  按需打开/关闭只读 journal，reader 无跨调用状态；保留返回 cursor 可在读取
  中断（`session_corrupt` fail-visible）或重连（新 `HarnessService`/新 read
  handle）后无重无漏续读。展示投影返回完整字段（大 media 以 `media_ref`
   引用，`retrieval="event.detail"`；items 只含当前页完整 unit，limit =
   unit 数默认 20/范围 1..100，没有 max_bytes/8 MiB 页预算，cursor 只落
   unit 边界），`event.since/detail` 保持完整 payload。
  不新增 activity persistence/schema，不引入 Host
  daemon/IPC/第二 runtime/第二真源。
- **live observer / feed-live**：runtime-live `(T,T)` 复用
  `Attachment.role="observer"`（无 writer lease/controller、不新增 runtime/
  工具/模型装配）；底层 attachment 不再为 observer 时读取 fail-closed
  `permission_denied`；`session.close(read_handle)` 关闭自身订阅并只释放
  自身 observer。feed-live `(T,F)`（R2 共享 Host/child 公开路径）支持
  `event.follow` + durable 读，不附着 runtime；`event.follow` 仅 live 句柄
  （controller/observer `SessionHandle` 或 `SessionReadHandle` T,F/T,T），
  durable `(F,F)` 统一 `read_only_live_unavailable`。
- **共享 HarnessHost / child 启动（R2）**：`deeparche.product.harness`
  公开导出 `HarnessHost`；同进程多个 `HarnessService(..., host=shared_host)`
  显式共享已打开 runtime observer 与 live feed 注册表；未共享 Host 隔离回退
  durable。注册表键 `(canonical_work_dir, session_id)` 精确查找、不枚举/
  不跨 root 猜测/不提供公开列表；只定位不授权（合法 canonical `SessionRef`
  即进程内访问凭据；无新增用户 ACL/认证；多租户拆 Host/service/进程）；
  generation/owner 只读；旧 generation ⇒ `stale_generation`；同 key 新 feed
  被接受替换旧活跃 feed 时（旧更高 generation 活跃拒绝/同 feed 幂等/旧已
  关闭幂等），Host 在释放 `_feed_lock` 后对旧 feed `close("stale_generation")`
  （旧订阅立即 stale，不持 Host 锁 close）；runtime/child 启用注册、关闭/
  结束/异常注销无幽灵 feed；同进程实时流（无 IPC/daemon/HTTP/SSE/Auth）。
  所有子代理 `run_subagent` 路径（background/nested/fork/
  resume/无状态）启动即经注入 sink 注册 `LiveSessionFeed`（orch 不 import
  product）并发布文本/工具/审批/错误/状态（running/retiring/settled）事件；
  持久子代理在 reserve_sid/build 成功后、实际运行前经既有 SessionStore 写
  最小 meta/index（复用格式；status=running、parent/root/lineage 等）并追加
   `sys_subagent_start`（seq=1），fresh running child durable 可解析、可读
  已提交事件；终态按真实 result（ok/error/cancelled，不伪造 completed；崩溃
  保留 running 按现有恢复语义续接）；lease/roster/reserve_sid/fork/delete/
  cleanup/root provenance 不回归，旧格式 0 兼容。child `turn_status` 受锁
  单调生命周期：合法序列 `running→settled`、`running→retiring→settled`、
  `retiring→settled`（预取消直入 retiring，不要求 running 前置），禁止
  `retiring→running`；重复取消/cancel_all/cancel_subagent 幂等；`settled`
  唯一且在 `_run` 持久化/roster 终态确定后按真实 status（含 cancelled 标记）
  发布；异常时 `_final_persisted=True` 不被 error/cancelled 覆盖，未持久化按
  `is_cancelled` 判 cancelled/error，非持久按 result.status/取消凭据，
  live/durable/result/roster 口径一致（roster 保持既有单调），不伪造
  completed。2.5c：save_index/启动 meta 与 `sys_subagent_start` 之间存在
  durable 可见 running 而未写 start 的微窗口残余，恢复走既有续接路径（不做
  强原子性）。2.5d：child generation 固定 1，结束/resume 后 WebUI 重新
  `session.read`。2.5e：`AgentLoop.cancel()` 只作用于当前/初始 token，新
  `run_stream` 建新回合 token 不污染未来回合；预取消由 runtime/subagent
  取消旗标/`_cancelled_sids` 处理，渠道/产品走 Harness PyAPI。
- **LiveSessionFeed / LiveEvent**：generic 原语在 `orch/service/live_feed.py`
  （无 product 依赖，不导出）；durable 事件在 EventLog 提交后发布（原 seq
  不变），ephemeral 由 root runtime 实时事件源发布（`text_delta`/
  `reasoning_delta`/`reasoning_end`/`tool_progress`/`approval_request`/
  `approval_state`/`turn_status`(running/retiring/settled)/`queue_state`/
  `compaction`/`warn`/`error`/`done`/`step_ready`；带单调 `live_seq` 与
  `durable_anchor_seq`，不落盘）。ring 512 events / 2 MiB + 每订阅有界队列
  /字节预算；慢消费丢弃标 `lagged`/`resync_required`，发布者永不等待/
  阻塞 writer；合法满 ring 重放（≤ 订阅事件/字节预算，恰好满额合法）接受，
  重放后下一事件仍受订阅队列预算约束；payload 发布/每订阅交付/LiveEvent
  投影深拷贝隔离快照（生产者/订阅者/多订阅/replay 互不污染，不可拷贝
  fail-visible）；游标过期/缺口/未来游标 ⇒ `resync_required`，generation
  切换/旧 feed/替换旧 feed ⇒ `stale_generation`；`close`/`flush` 幂等、
  订阅显式 `close()` 清 terminal/队列后 next 为 None（未显式 close 的慢消费/
  stale 仍可见）、只释放自身、无后台线程/无泄漏。`event.follow(handle, *,
  after_live_seq=0,
  include_ephemeral=True) -> Iterator[LiveEvent]`；`LiveEvent` 冻结 DTO
  （`ephemeral`/`live_seq`/`kind`/`payload`，durable 附 `event: EventEnvelope`，
  ephemeral 附 `durable_anchor_seq`）。`event.stream` 保持完全不变（有限/
  轮询/EventLog 单源）。R1 仅同进程实时流，不做 HTTP/SSE/Auth/跨进程。
- **子代理示例**：parent/child 为普通 session，按 child id 读取；`state.info`
  给出 `agent_kind="subagent"` / `parent_session_id` / `root_session_id` /
  `depth`；读取 parent/child 均不 acquire/release 任一 writer lease，不影响
  其 writer runtime/lease。

```python
from deeparche.product.harness import (
    HarnessHost, HarnessService, SessionReadHandle, SessionRef,
)

shared = HarnessHost()
service = HarnessService(work_dir, host=shared)
child = service.session.read(SessionRef(work_dir, child_session_id, 0))
assert isinstance(child, SessionReadHandle)
state = service.session.state(child)
assert state.info.agent_kind == "subagent"
cursor = service.event.since(child, 0, limit=500).next_cursor
# 运行中 child（同 Host 注册 feed）⇒ child.live=True, runtime_attached=False
```

详见 `CONTRACT.md` §产品·harness 与 `docs/integration.md`。

## 工具状态只读访问（Harness State Access——PLAN-000469）

`HarnessService.state` 读取的是**工具自持的会话 `.state/`**
（`<sessions>/<sid>/.state/<namespace>.json`；落点/信封/key 校验单源
`product/tools/_state.py`），与 `HarnessService.session.state` 不是同一概念：

| 面 | 数据源 | 语义 |
|---|---|---|
| `session.state(ref)`（`SessionState`） | EventLog/meta 投影 | 会话运行态/索引：info/latest_seq/compaction/view_epoch/计数/runtime 投影 |
| `state.list/read/watch(ref)` | 工具持久化 `.state/` | 工具自定义 JSON：list 只给元数据、read 返回完整 data、watch 只读变更 |

只读边界：`StateAccessService` 只有 `list/read/watch`，**没有 write/delete**；
不打开 runtime/writer lease，不写盘，不写 EventLog/模型上下文，也不自动
推送 WebUI。`.state` 的写入仍由工具自己经 `ToolStateStore` 完成；Harness
不解释 todo/goal 业务字段，也不建立第二套状态实现。

watch 不产生第二事件源：变更检测由**进程级共享 `StateWatchHub`** 提供——
每进程一个轮询线程（不是每订阅一个），每 tick 每个有订阅的会话只 scan
一次；订阅 key = canonical 会话 `.state/` 目录 + namespace filter
（`work_dir` 不是 key）；同进程多个 `HarnessService` 共享同一 Hub，同
`work_dir` 的多进程各自独立 Hub、只经文件系统感知变化。每订阅独立
baseline；首项是 metadata-only `snapshot`，随后按 revision（文件字节
sha256）去重发 `updated`/`deleted`；无订阅者停止轮询，`close()` 只退订。
默认 `poll_interval_s=0.5`，进程级保护线
`max_subscriptions=8192` / `max_sessions=1024`；`[state_watch]` 只读用户级
`~/.deeparche/deeparche.toml`（`work_dir` 本地同名节不生效）。watch 不写
EventLog、不产生模型事件、不自动推送 UI。

读取与订阅边界：`read` 返回调用时刻**最新**记录（`revision` 仅文件字节
sha256 变更坐标），不是 `snapshot@revision` 历史读取；watch 按 namespace
合并中间写（每 namespace 只保留最新待发 revision，不保证逐条迁移可见），
无 replay/cursor，断线/重连/重启须重新 `list`/`read` 建快照后再订阅；
`next(timeout)` 同步阻塞，异步 WebUI 需自建线程/队列适配。live handle 的
`list/read/watch` 复用 observer/attachment/runtime generation 校验
（closed/伪造/失效 fail-visible）；watch 订阅绑定该生命周期：handle
close、generation 变化、session 删除/移动 ⇒ 该订阅可见失败并停止，不自动
rebind，兄弟订阅/其他会话继续。单 Hub 线程每 tick 逐会话串行 scan（一个
慢会话会推迟后续会话，不是跨会话并行隔离）。SSE/多标签广播/面板生命周期
与异步适配归 WebUI；上游不提供渠道/传输协议、不自动推送。

```python
from deeparche.product.harness import HarnessService, SessionRef

service = HarnessService(work_dir)
handle = service.session.read(SessionRef(work_dir, session_id, 0))
page = service.state.list(handle)                 # metadata-only
record = service.state.read(handle, "todo")       # 完整 data
with service.state.watch(handle) as watch:        # snapshot → updated/deleted
    for change in watch:
        ...
```

详见 `CONTRACT.md` §产品·harness「工具状态只读访问」与
`docs/integration.md` §7。

## Dependency Rules

- **Core Layer**: Only depends on Python standard library. Same-layer internal imports allowed.
- **LLM Layer**: Only depends on Core layer.
- **Orch Layer**: Only depends on Core + LLM layers（工具注册经回调注入——零依赖 builtin）。
- **API Layer**: Only depends on Core + LLM + Orch layers（展示服务层——不依赖 cli/tui/builtin；
  展示注入经 CommandContext 回调——反向依赖禁止）。
- **CLI Layer**: Can depend on all other layers（含 api——业务命令/事件/收尾共用）。
- **Builtin Tools**: Only depends on Core layer's ToolRegistry.

> 2026-08-16：TUI 归档（`code/archived/tui/`）——依赖规则中 tui 层移除；
> 重做时按 cli 同规则加回。

依赖检查：`python scripts/check_dependencies.py`（层规则见脚本 LAYER_RULES）。

## 配置层级与派生定制（2026-10-03——两级来源·来源唯一）

两级来源（全部锚定、无向上扫描——所见即所得）：

| 层 | 位置 | 用途 |
|----|------|------|
| 本地级 | `./.deeparche/deeparche.toml` | 个人覆盖（不入库） |
| 用户级 | `~/.deeparche/deeparche.toml`（旧路径 %APPDATA%/~/.config 仅读取兼容） | 全局兜底 |

- **来源唯一**：两级中**首个“有配置”的层即工作区**（判据 = 该层存在任一配置文件
  ——`deeparche.toml` / `permissions.toml` / `.env`）；命中后**读与写都只指向它**
  ——不合并、不覆盖，低层键不渗入（两处都放配置 ⇒ 用户级不生效，启动可见提示）
- `.env` 只读**来源层**的那一个（与 toml 同层）；其已配置的键优先于系统环境变量
  （精确 > 模糊），未覆盖的键才回落系统环境。密钥只进 .env
- 项目仓库级（`./deeparche.toml` + `./.env`）旧设计不存在；不探测、不读取、不提示。
- 派生定制（二次开发零改代码）：`DACH_CONFIG_FILE`（toml 文件名覆盖）、
  `DACH_LOCAL_DIR`（本地级目录名覆盖）——必须设为系统环境变量
- **默认工作区启动偏好**：当前来源层 `[workspace].default = "<绝对路径>"` 是保留
  标量（不是工作区条目，不进入 entries_for/trust/alias/pinned）。统一走
  `load_config(cwd, env=effective, missing="ignore")`：`effective` = 当前 source
  `.env` 覆盖 `os.environ`（纯读取，不写 `os.environ`、不调用 `load_env`）；
  default 支持 `${VAR}`（解析后仍须为绝对路径）；无关字段缺失变量不告警，无关
  配置错误 fail-visible。CLI 启动优先级：显式 `--work-dir` > 当前 source 的
  default > cwd；local 遮蔽 user（local 无 default ⇒ 不偷读 user default）。
  default 不授予信任（仍需登记或 `--allow-workdir`），无效/未登记 fail-visible；
  `config init|auth`、`--help`、`--version` 与 `resolve_work_dir(None)` /
  `ProductRuntime(work_dir=None)` 不应用 default。
- **环境变量解析**：`load_config(work_dir, *, env=None, missing="warn")` 默认
  `missing="warn"`（告警并保留原样；`error`/`ignore` 可选）；`env=None` 用
  `os.environ`，传入 Mapping 时只读该映射。`read_env_values` 纯读取来源层 `.env`
  （不写 `os.environ`），`load_env` 复用同一解析器。`headers` 子树延迟模板；
  typed env 仅对 schema-aware 已知字段且 env-origin 字符串按 int/float/bool 解析
  （字面量不做类型转换，字面类型错误仍 fail-visible）。`ResolvedConfig.provenance`
  sidecar 记录 literal/env/mixed/missing/template/default（只记变量名，不返回值），
  不进入 data/写盘/缓存。
- auth 向导：`deeparche config auth [--target local|user]`（默认写入本地级——安全默认）

## 新增能力面（2026-08-14~16 维护期——债务清偿）

| 能力 | 入口 | 归属 |
|------|------|------|
| 提示词配置面（A1） | toml [prompts] title_prompt / subagent_system_template 等（键 = prompts_cfg 读取面） | orch/agents.py + api |
| hook 配置级注册（A2） | toml [hooks] paths；agent.toml [hooks].paths（相对预设目录） | orch/hooks_loader.py |
| 采样参数面（A3） | toml [models."*"] temperature/top_p/stop/penalty + extra_body/extra_kwargs 透传 | llm/adapter.py SamplingConfig |
| 有状态单轮 | CLI --exec "/sessions resume all <id>" --task "…" | cli/tasks.py `_run_task(env, ...)`（共享 env/context/loop/journal） |
| 有状态子代理 | subagent 工具 subagent_id/persistent 参数；预设 [agent].persistent 类型声明 | orch/subagent.py |
| 结构化工具错误码 | 六码 TOOL_TIMEOUT/PERMISSION_DENIED/SANDBOX_BLOCKED/TOOL_CRASH/TOOL_CANCELLED/TOOL_INVALID_ARGS + ToolError 哨兵 | core/errors.py |
| 运行时不变量 | 默认 warn / DACH_STRICT_INVARIANTS 抛错 | core/invariants.py |
| 发现机制明确化 | 锚定+声明（agents/skills/AGENTS.md 无隐含扫描；技能加载含基准目录说明） | orch/agents.py + skills.py + instructions.py |

## Import Rules

**✅ Correct - Absolute imports:**
```python
from deeparche.core.types import Part, Turn
from deeparche.llm.adapter import ProtocolAdapter
from deeparche.orch.session import Session
from deeparche.product.api import ProductRuntime
```

**❌ Incorrect - Relative imports:**
```python
from .types import Part
from ..llm import adapter
```

## Module Responsibilities

### Core Layer

- **types.py**: Basic data structures used across all layers
- **context.py**: Conversation history and context budget management
- **tools.py**: Tool registration and execution management
- **loop.py**: Agent main loop (think → act → observe)
- **permission.py**: 权限最小内核（Resource/Rule 契约 + evaluate 纯匹配 + build_resources；规则集与策略在 orch/approval.py）
- **hooks.py**: Hook system for lifecycle events
- **compaction.py**: Context compression with LLM summarization
- **filters.py**: Stream filtering for environment details
- **display.py 已删除（2026-10-21）**：输出历史迁至 `product/cli/history.py`（显示契约 = AgentLoop 的 StreamEvent 事件流；DisplayBackend 已于 2026-09-10 删除）
- **media.py**: 媒体基础常量与格式判定（MIME 白名单/扩展名映射/模态判定——通用文件格式知识，零依赖）
- **environment.py**: 环境信息收集（OS/shell/工作区——环境块数据源）
- **background.py**: 后台任务容器（BackgroundRunner——wait_all/wait_one/drain_results/tick）
- **sandbox.py**: 沙箱执行器（Docker/Subprocess 回落；安全隔离）
- **errors.py**: 结构化工具错误码单源（六码 TOOL_TIMEOUT/PERMISSION_DENIED/SANDBOX_BLOCKED/TOOL_CRASH/TOOL_CANCELLED/TOOL_INVALID_ARGS；ToolError 哨兵经 execute_parallel 异常映射产出结构化字典结果——机器路由旁路不进模型字节）
- **invariants.py**: 运行时不变量双态 helper（默认 warn / DACH_STRICT_INVARIANTS 抛错）

### LLM Layer

- **adapter.py**: Protocol adapter for different LLM APIs (OpenAI Compatible, Responses, Claude)
- **client.py**: Unified LLM client with retry logic
- **media.py**: 协议媒体块构造与能力门控（PROTOCOL_MODALITIES/media_block/placeholder/官方 Token 估算）
- **pricing.py**: Model pricing and cost tracking（通用计费原语：
  ModelPricing/PricingSnapshot/CostTracker/CostEntry/TurnCost/cost_of；
  不读取 `sys_turn_meta`、不承载产品 step 查询/状态投影——StepCostView
  属产品层 `product/orch/cost_view.py`）
- **stream_parser.py**: SSE stream parsing for different protocols
- **fallback.py**: 供应商回落（主供应商失败 → 备选供应商）

### Orch Layer

> **2026-10-21 B4 标注**：本节至 CLI Layer 为 S3 分层迁移前的手写说明。
> 当前实际位置以顶部生成树为准：通用编排在 `orch/`，产品编排在
> `product/orch/`，服务契约在 `product/api/`，展示在 `product/cli/`；
> 飞书通知工具在 `product/tools/packs/feishu_notify/`（入站渠道已归档）。
> 下方旧路径仅作历史参考，不得作为接入依据。

- **session.py**: Session management with cache-friendly design
- **config.py**: 配置加载——两级来源（2026-10-03：本地级 ./.deeparche/ + 用户级
  ~/.deeparche/——首个“有配置”的层即工作区（来源唯一）、无向上扫描）
  + 模型能力表 + 运行时配置
- **providers.py**: 供应商管理（load_providers / resolve_api_key / select_model / rebuild_llm）
- **hooks_loader.py**: 配置级 hook 加载器（2026-08-16 A2——toml [hooks] paths
  与 agent.toml [agent] hooks 的 importlib 加载；失败显式报错）
- **assembly.py**: 装配服务——`assemble_session(AssemblyConfig) → AssemblyResult`
  （CLI/TUI 同一入口；tools_description 装配期一次——缓存安全；subagent 工具
  注册经 `subagent_tool_register` 回调注入——orch 零依赖 builtin）
- **actions.py**: 动作服务——业务命令实现（`cmd_*`，CommandContext 权威定义）
  + `rebuild_context_for_resume`（/sessions resume 核心逻辑——CLI/TUI 共用）
- **agents.py**: 智能体预设——发现/加载/`AgentCatalog`（命令边界 refresh/resolve）/
  `apply_preset`；identity 固定 system；workspace context 走 user 通道；
  内置 `product/agents/builder`（创建 Agent/Tool/Channel）；提示词单源
  （`FRAMEWORK_PROMPT` / `TOOLS_DESCRIPTION`）
- **subagent.py**: 子代理调度——配置解析/配额/审批 pending 通道/生命周期工具
  （`subagent_wait/status/cancel/session/list/cancel_all`——
   管理工具集 7 件——2026-08-19）/`parse_subagent_policy`（wait_timeout 配置化）
- **revert.py**: 回滚——文件快照逐轮恢复/`revert_stack` 软回退/`record_turn_snapshot`
- **checkpoint.py**: git 快照仓库（`SnapshotRepo`——基线/检查点/变更文件提取）
- ~~mcp.py / skills.py~~：**2026-08-24 已迁 builtin/**（builtin 独立工具域——方案 C 定稿）——本节不再包含；见 Builtin Tools 节
- **instructions.py**: 指令加载与文件监视（Kilo SystemContext 同构）——AGENTS.md
  新会话注入 system（baseline）；变更检测 → 轻量提醒追加对话流（内容不注入、
  不修改 system）；只监视项目记忆 `documents/` 的 Markdown 变更（不监视 record/
  旧目录，不自动注入内容）。记忆由 `memory` / `memory_docs` 主动读写，文档由
  file 工具维护（两工具 + 共享检索底座见 Builtin Tools）
- **bootstrap.py**: Agent composition root — `build_agent()` assembles LLM/tools/session/
  context/loop/MCP/skills/cost into a runnable `AgentComponents`. CLI 及其他入口
  复用此装配，不重复组装。内置工具注册通过 `register_tools` 回调注入
  （orch 不依赖 builtin 层，保持分层规则）。默认审批决策见 `default_safety_checker()`
  （策略闭包在 orch/approval.py）。

### API Layer（展示服务——2026-08-05 四层架构落地）

- **events.py**: 展示事件协议——`DisplayEvent`（reasoning/text/tool_call/tool_result/
  confirm_request/done/error + reasoning_end 标记 + step_ready（assistant durable
  后的**新 step**引用通知：step_id/step_index/assistant_event_id/turn_id + 单次
  usage；无新 step 的终态/取消不发，不含 cost——step 成本只读投影由产品层 cost.steps/StepCostView 承载））——展示层唯一消费契约
- **stream.py**: 统一流式消费器——`StreamSession(loop, input)` 迭代产出 DisplayEvent
  （EnvDetailsFilter 过滤/工具计时/消息收集/结束提醒——CLI/TUI 共用（子代理成本独立记账——2026-08-19），
  消除双展示各自实现的事件消费逻辑）
- **orch/log.py**（2026-10-21 由 core 迁入）: 会话消息日志——`SessionLog`（统一 reasoning_content 字段——
  /sessions revert /sessions resume /save /checkpoint 数据源）
- **commands.py**: 业务命令注册表——`CommandRegistry`/`CommandContext`（业务
  命令动作集中：/agent /sessions（list|resume|show|rename|copy|delete|fork|revert） /save
  /provider /model /thinking /checkpoint 等；**命令数权威口径 = register_commands 注册数**
  ——`check_doc_drift.py` 机械校验，此处不写死数字）；`emit(text, level)` 语义级反馈——展示层着色；
  confirm/select/render_history 经回调注入（api 零依赖展示层）
- **approval.py → 已迁 orch/approval.py**（2026-08-26 权限最终精简——规则集
  构建 + make_checker 策略闭包 + 审计编排归编排层；api 层不再含审批业务）
- **media.py**: 媒体附件（media_capabilities / build_media_parts——CLI --image/--audio/--video）
- **turn.py**: 回合收尾服务——`prepare_turn`（软回退永久化）/`finalize_turn`
  （消息入库/轮次快照/自动标题/会话保存；取消轮次仅入 user）
- **contract.py**: 渲染安全契约——事件内容一律视为不可信：CLI ANSI 原样安全；
  TUI markup 拼接前 `escape_markup()`（MarkupError 防护）；`truncate` 资源防护

### CLI Layer

- **main.py**: CLI entry and REPL loop（命令分发经 api 注册表——业务命令；
  本地命令 /clear /display /exit /q /quit /t（/N 为 /t N 快捷）保留；
  /help /verbose /cost-display 已收编到注册表；
  detach 等待策略——主回合结束、后台子代理继续）
- **renderer.py**: Display rendering for real-time and history（直接消费 StreamEvent
  事件流——2026-09-10 起不再继承已删除的 DisplayBackend；reasoning 全文 dim + thought (N chars) 摘要）
- **commands.py**: 本地命令（print_help——由 LOCAL_COMMANDS 表 + 注册表派生 / handle_transcript）
- **colors.py**: ANSI 颜色常量单源（2026-08-14 P3 边角——DIM/BOLD/CYAN/GREEN/
  YELLOW/RED/RESET 此前在 commands/renderer/main/picker 四文件重复；其余
  文件 re-export 保持既有导入路径兼容）
- **picker.py**: 交互选择器（interactive_select——/provider /model /agent 无参弹出；`/sessions resume <view>` 无 id 时在视图内选择）
- **auth.py**: API 密钥快速配置向导（2026-08-15——`config auth [--target local|user]`
  两级写入；密钥零回显、幂等；非 tty 降级 input 不阻塞）
- **prompts.py**: 命令清单单源说明（注册表 command_names() + cli/commands.LOCAL_COMMANDS
  ——补全/帮助派生自同一来源）

### TUI Layer（2026-08-16 归档 code/archived/tui/——冻结重设计，发行包不含）

重做时取回：与 CLI 共用装配/命令/回合收尾（api 层），textual 依赖随重做加回。

### Builtin Tools

- **file_tools.py**: File operations (read, write, edit, grep, glob——媒体编码单源 core.media)
- **shell_tool.py**: Shell command execution with safety checks（沙箱可插拔——
  沙箱版/直连版单一注册语义）
- **subagent_tool.py**: subagent 工具族（7 件——2026-08-19 管理工具集；结果格式化
  单源委托 orch.SubAgentManager.format_result）
- **minimal_subagent.py**: 极简子代理执行器（通道一——仅依赖内核；嵌套能力恒存在
  （无 allow_nested）+ max_total 每节点一份；2026-09-10 / S2 2026-11-30）
- **mcp.py / skills.py**: MCP 客户端管理 / Skill 发现与工具（2026-08-24 自 orch 迁入）
- **model_info_tool.py**: 模型目录查询（供应商/模型/档位/成本/能力——[subagent] allow_model_change 相关）
- **persistent_tool.py**: 持久化注入管理（persistent_list/add/set/show/remove）
- **repo_map.py**: 项目代码符号地图（AST + PageRank——2026-09-10 自 core 迁入）；
  工作区目录遍历复用 `file_tools.WorkspaceScanPolicy`（与 code_index 同源）
- **shell_manual.py / todo_tool.py / webfetch_tool.py**: 操作手册/任务清单/URL 抓取
- **memory_tool.py / memory_docs_tool.py / _memory_search.py**: 统一记忆工具（两工具 +
  共享检索底座；同一 builtin `memory` 能力包注册）：
  - `memory`：结构化 record（scope=session/project/global；
    search/list/read/save/forget；固定 schema 含 offset 无 form/path；主动调用、
    不自动注入）；`list` 默认 all、type 可选无需 query、limit 复用 `search_limit`
    （0=不限）、offset 非负分页、按 `(updated_at desc, id asc)` 排序，返回完整基础
    元数据 + 有界 `body_preview`（截断显式标记 + `read <id>` 提示）+ total/has_more/
    next_offset 页脚，只读不写盘；search 空 query 提示 `action="list"`，`*` 非通配；
  - `memory_docs`：project/global Markdown 只读（search/read；固定 schema 无 session/
    save/forget/form/id/title/body，不新增 list/不改 schema；文档由 file 工具维护；
    安全剪枝隐藏/.git/二进制/超大/越界 symlink）；共享单字 CJK fallback 与截断提示；
  - 共享底座 `_memory_search.py`（复用 `_bm25.py`）统一 BM25/分词/CJK/snippet/
    score floor/limit/结果格式；单字 CJK 查询走有界确定性 substring fallback，
    多字中文/ASCII 仍走原 BM25（`_bm25.py` 多字语义未改）；摘要/列表预览被裁显式标
    `[摘要已截断；用 read <locator> 查看全文]`（保留 `…`；预算/页脚保护共用）；
  - 存储（paths 单源）：session record 保持 `<sessions>/<sid>/.state/memory.json`
    （`.state` 零改造；无 session 文档）；project record
    `<workdir>/.deeparche/memory/memory.json` + docs `.../documents/`；global record
    `<user_root>/.deeparche/global/memory/memory.json` + docs `.../documents/`
    （`user_config_dir()` 单源、用户级/工作区外/不与 project 重叠）；project/global
    record 经 `ToolStateStore(tool="memory")` + `FileLock` + 进程内锁 + 原子 RMW；
  - 旧 project `{project,timeline}` 文档不自动迁移/双读（手工移入 `documents/`）；
    `recall` 已完全移除（无 alias/旧配置映射/旧键忽略）。
- **registry.py**: 内置工具全集注册（CLI/TUI 单一事实源）

## 术语约束（Terminology Contract）

统一推理内容相关术语，防止"双名称"导致的维护性崩塌（历史教训：
`reasoning`/`thinking` 混用曾造成流式推理事件在链路中静默丢失）。

### 依据（参考项目官方表述）

| 参考项目 | 协议层（供应商字段） | 内部数据模型 |
|---|---|---|
| DeepSeek-Reasonix | `reasoning_content`（API 字段） | `ReasoningContent`（Go 结构体字段） |
| kilocode | `reasoning_content` / `reasoning_text`（协议） | `type: "reasoning"`（内部消息模型） |
| MiMo-Code | `reasoning_content`（round-trip 必需字段） | — |
| Anthropic（协议特有） | `thinking`（blocks / thinking_delta / thinking 参数） | — |

**结论**：`reasoning` 是统一术语；`thinking` 是 Anthropic 协议特有命名。

### 约束规则

| 层 | 规则 | 示例 |
|---|---|---|
| **统一事件契约** | 事件类型一律 `"reasoning"` | `StreamEvent(type="reasoning", delta=...)`；`loop` 对外只产 `"reasoning"` |
| **数据层** | Turn part type 一律 `"reasoning"` | `Part(type="reasoning", text=...)` |
| **协议层（源字段）** | 供应商字段名原样保留，不出现在统一契约 | `reasoning_content`（兼容协议）、`thinking` / `thinking_delta`（Anthropic） |
| **协议配置类** | `ThinkingConfig` 保留（对应协议 `thinking` 参数） | 仅 llm 层使用 |
| **兼容输入** | 第三方 LLM 若产 `"thinking"` 事件，loop 接受并归一为 `"reasoning"` | `event.type in ("reasoning", "thinking")` |
| **展示层** | 渲染方法命名 `reasoning_*` / `on_reasoning` | `renderer.reasoning_delta()` |
| **内部变量** | 非契约的局部变量可自由命名（`thinking_buf` 等） | 不参与契约 |

### 检查方式

```bash
# 契约点不应出现 "thinking"（协议源字段与兼容层除外）：
#   event.type == "thinking" / type="thinking" / on_thinking / thinking_delta 等
python scripts/check_terminology.py   # 如启用
```

## 提示词可配置性（Prompt Configurability）

内置提示词全部可传入/可覆盖，分层职责：

| 层 | 覆盖方式 | 可覆盖项 |
|---|---|---|
| 内核（core） | 构造参数 | `CompactionPolicy(summary_prompt=)`（摘要提示词）、`AgentLoop(messages=)`（压缩/doom loop/max_turns 反馈消息，见 `DEFAULT_LOOP_MESSAGES`） |
| 编排（orch） | `BuildConfig` | `summary_prompt` / `loop_messages` / `env_block`（环境块模板，见 `DEFAULT_ENV_BLOCK`）/ `memory_note_template` / `instructions_template` / `reminder_templates`——build_agent 透传给内核 |
| 展示（cli/tui） | `deeparche.toml [prompts]` 节 | `framework_prompt` / `tools_description`（覆盖内置默认——`FRAMEWORK_PROMPT` / `TOOLS_DESCRIPTION` 单源在 `orch/agents.py`，CLI/TUI 共用基座）及以上全部项 |

规则：所有提示词为**装配期静态**（会话内 system 字节不变）——不破坏前缀缓存；`None` = 使用各层默认值（默认值与历史行为一致）。

## 后台任务等待语义（wait_policy）

| 策略 | 语义 | 使用方 |
|---|---|---|
| `wait_all`（引擎默认） | done 前等待全部后台任务完成并注入结果（主回合不空悬） | API 使用方显式选择 |
| `detach`（展示默认） | done 直接返回——后台任务继续运行；结果由上层 drain（CLI 输入前 / TUI 每秒刷新）收集——打印 + `context.inject`（一次性——下轮模型可感知） | CLI/TUI（"主等待、子继续"） |

## 审批事件通道（confirm_request——2026-08-26 最终精简）

- 主代理工具审批：`confirm_request` 事件 → 展示层弹窗（CLI prompt_toolkit /
  TUI 内联面板）→ 决策经 `loop.resolve_confirm` 三值回传（approve / deny /
  remember——remember = 会话内同类放行——loop 持有缓存）
- 子代理审批（2026-08-19 恒上浮——用户定稿）：pending 队列阻塞（子代理
  线程）→ 父线程 tick 弹窗 → 决策经 `resolve_approval` 回传
- 最小语义（2026-08-26 用户定稿）：**审批开关缺省关**——直接调用内核
  （evaluate——无 checker）工具全部放行——开发者需要审批时显式开启
  （permissions.toml `[approval] tool_confirmation = true`）并注入 checker
- 职责分离（最终形态）：
  - 内核（core/permission.py）：Resource/Rule 数据契约 + evaluate 纯匹配
    （规则参数化 → allow/deny/None——未命中不落策略）——审批原语在 loop
    （yield confirm_request → resolve_confirm）
  - 编排（orch/approval.py）：规则集构建（来源层 permissions.toml + 默认
    资源 pack）+ make_checker 策略闭包（资源级匹配 + 越界检查 + 未命中策略）
    + 审计——注入 loop.safety_checker（loop 零权限知识——只有 ask 协议）
  - 决策来源透明：内核不管同意/拒绝来自配置规则还是用户审批
- 旧机制（状态机 request/pending/reply、request_permissions 工具、on-request
  模式、多审批人、运行时写盘）已删除——不复活

### 工作区根与资源规则（当前）

```toml
[workspace."D:/projects/app"]    # 信任工作区（键控登记；路径按绝对路径解析）
name = "app"
[permissions]
rules_mode = "extend"            # extend（默认 pack + rules）| replace（仅 rules）
rules = [
  { action = "read",  resource = "fs:**", effect = "allow" },
  { action = "write", resource = "fs:**", effect = "allow" },
  { action = "edit",  resource = "fs:**", effect = "allow" },
  { action = "grep",  resource = "fs:**", effect = "allow" },
  { action = "glob",  resource = "fs:**", effect = "allow" },
  { action = "*", resource = "cmd:mkfs*", effect = "deny" },
]
```

- **cmd 是前缀语义（非 glob）**：`cmd:foo` ≡ `cmd:foo*`；任意命令写 `cmd:*`；
  `cmd:**` 永不命中——加载期点名告警。
- **资源级裁决**：每个 Resource 独立匹配；同资源 deny > allow；跨资源
  deny > ask > allow；规则顺序不是安全优先级。`Rule.effect` 只有 allow/deny。
- **默认 pack**：action=`*` 的明确危险设备 fs 规则；安全目标不生成 deny。
- **工作区 fs 编译**：`fs:**` 在 build_rules 编译期展开为每个信任根的
  `fs:<root>/**`——根内命中、根外未命中；越界判定走同一 roots 集合。
- **路径归一化**：生成 fs 资源前做 `//`、`.`、`..` 词法归一；相对路径必须
  有 work_dir；不解析 symlink、不改变执行文本。

## 工具契约（Tool Contract）

- 工具执行函数必须返回字符串
- **返回字符串以 `Error:` 开头 = 工具失败**（AgentLoop 据此判定 `tool_status="error"`）
- 工具参数类型自动转换（字符串 → 整数/浮点数），见 `core/tools.py`

## 能力双通道注册规范（2026-08-25 定稿——分离注册重建）

**核心**：给模型的（工具）与给用户的（命令）是**两个独立数据结构、两条原生
视图**——注册函数合一产出两者——可见性由注册位置显式决定——无派生无过滤。

```python
# core/tools.py——ToolDef（模型通道）与 CommandDef（用户通道）并列独立类
registry.add(ToolDef(name="read", ...))                 # → 模型视图（list_schemas）
registry.add_command(CommandDef("/tools", "列表", h))    # → 用户视图（REPL /xxx——免审批）
```

| 通道 | 数据结构 | 入口 | 调用者 | 权限 |
|------|---------|------|--------|------|
| model | `ToolDef` | `list_schemas()` → tools 参数 | 模型 | 工具调用面；`risk_level`/`permission` 是风险/审查元数据（reviewer 参考），**不是**审批执行开关 |
| command | `CommandDef` | `find_command()` → REPL /xxx | 用户 | **免审批**（用户明确调用） |

**CommandDef 字段**：`name`（含 / 前缀）/ `help`（/help 展示）/ `handler(ctx, arg_str)`
（ctx duck typing——不 import 上层——builtin 零依赖 api）/ `aliases`（并入查找表）。

**ToolRegistry 命令方法**：`add_command`（**幂等替换**——同名覆盖不抛错——
防重复装配/热重载）/ `find_command`（split 首词 + 小写 + 别名解析）/
`list_commands`（按 name 去重排序）/ `command_names`（含别名——Tab 补全单源）。

**ToolRegistry scope 替换**：`replace_scope(scope, register)`（2026-12-01）——
`snapshot -> unregister_scope(scope) -> register(self) -> 失败 restore`。只替换
该 scope 的**工具**；命令/别名归包注册（`RegistrationPlan`）管理。用于 MCP
`mcp__<server>` 整组注册/重绑定：预期刷新不触发同名覆盖 warning，真正跨源
同名仍由 `_insert` 可见；不得用它绕过包 registrar 的 commands/aliases 替换。

**双视图洁净（硬契约）**：
- 模型视图 = `_tools`（list_schemas 纯三字段 name/description/parameters——
  **零命令零 meta**——缓存红线）
- 用户视图 = `_commands`——命令独立存在（可无对应工具——如 /tools——
  纯用户入口；工具可无对应命令——如 read——纯模型能力）
- `clone` **零命令**（视图构建原语）；智能体/子代理消费端由
  `CapabilitySetBuilder` 在该工具视图上注入命令层（always-on + 包命令），
  不依赖 clone 复制命令
- 共享函数是**显式选择**（命令 handler 闭包调工具 fn）——不是机制耦合

**注册归属（同一注册表——builtin 10 + api 31 = 41；命令数权威口径 =
register_commands 注册数，check_doc_drift.py 机械校验）**：
- builtin 能力命令（10）：/tools（registry——独立实现）/notices（通知投影）/
  code_index（代码索引）/todo（todo 清单）/skills（skills——薄封装 skill_list）/
  persistent（persistent_tool——含 set/show/remove——handler 原在 api 迁入）/
  mcp（mcp——薄封装 _cmd_dispatch）/subagent（subagent_tool——名单
  list/add/remove/cancel；handler 原在 api 迁入）/goal（goal pack）/
  feishu（feishu_notify pack）——随工具
  注册函数合一产出；/tools /notices 为 builtin 全局命令；hot_reload 工具由
  product:hot_reload pack 提供，/reload 为 api 全局 always-on 命令。
- api 业务命令（31）：`register_commands(scoped)`——always-on 层随每个
  scoped registry 构建注入（0.50.0 Phase 3；不再装配后补注册 master）；
  子代理 scoped registry 同样注入（工具级 invocation 不清命令）；子实例
  全局 + 类型级 MCP 由 `agent_instance_loader` 以独立 manager 启停
  （builder 不物化 MCP——无双启）
- 展示本地命令（cli）：/clear /display /exit /q /quit /t（/N 为 /t N 快捷）

**消费路径**：REPL 分发 = 当前 scoped `find_command`（单源——无 scan 兜底）；
completer 补全 = 当前 scoped `command_names()`；`/tools` 显示当前 scoped
（handler 经 ctx.tools——切换后反映当前能力集）。

**判定标准（新增能力时的注册位置）**：
- 模型执行任务需要 → 注册**工具**（参数化 schema；审批由 permissions.toml 规则决定）
- 用户手动操作需要 → 注册**命令**（字符串参数——免审批）
- 两者都需要 → 同一注册函数内分别注册（共享底层函数——显式选择）
- 都不要 → 不注册

**废弃机制（不复活）**：ToolDef.meta 字段、api/command_sources.py
（scan/merge/make_execute）、"command-only 工具"概念——一律不再使用。

## 智能体能力管理（2026-08-25 定稿——tools 管理器统一）

**核心**：智能体的能力面（哪些工具可见）由**声明式工具过滤 + 智能体级能力**
表达——`AgentPreset.read_only`（2026-08-24 的"只读视图原语"）**已移除**
（粗粒度按工具性质一刀切——plan 智能体连计划文件都写不了——设计缺陷）。
`ToolDef.read_only` 保留（工具性质标注——非权限字段）。

**智能体级能力面（agent.toml）**：

```toml
[agent]
name = "plan"
tools = ["tools/plan_writer/tool.toml"]   # 智能体级专用工具（仅此智能体可见）

[tools.policy]                              # 工具面策略（六字段——工具级过滤）
only_tools = ["read", "grep"]                # 缺省=全部；[]=空集
exclude_tools = ["write", "shell_execute"]
```

- **工具面策略**：global / agent / 子代理同构 `[tools.policy]` 六字段；先合并为
  单一 effective policy（only 交集 / exclude 并集 / exclude 胜出）。资源/包级
  在注册前整包跳过（命令随包）；工具级视图构建 = `CapabilitySetBuilder`
  （`agent_tools_view` 为兼容包装——内部同一构建器；只有 only/exclude，无自动保留）。
- **智能体级能力（0.50.0 Phase 3）**：`[agent] skills/tools/mcp`（相对
  agent.toml）先作为**定义**进入定义池；每个 agent 状态由
  `CapabilitySetBuilder(effective policy)` 构建**一份 scoped registry**——
  包拒绝 -> 整包工具/命令不注册、MCP 不连接；准入 -> 完整能力。
  scoped registry 是唯一消费源（REPL/API/动作/`/tools` 均读它）；master
  只作定义池/诊断，不承载运行期 MCP/技能/子代理注册。
- **注册/卸载顺序**：切换时先卸载上一预设的智能体级定义/技能目录，再构建
  当前 scoped registry（旧工具不得进入新能力集）。
- **热重载事务（2026-12-01）**：源仍只有 `tools` / `mcp`。`tools` 源刷新在
  work clone 上经 `RegistrationPlan` 按包原子替换 tools+commands+aliases，
  包删除/改名由 catalog 退役；`mcp` 源把 `MCPManager` rebind 到 work clone 再
  aggregate（start/stop/restart/sync 全部作用于 work），成功提交后 manager
  指回原表；失败不提交 work，但清理原表受影响的 `mcp__<server>` scope，
  保证 registry/session 一致、无 stale 工具。global 与当前 agent 同名 server
  按 agent 覆盖 global（global 同名项让位、旧 owner 清理）并 warning；
  agent→agent 同名切换则在当前 agent sync 前先停旧 agent owner/session，
  由当前 agent 接管，不产生 "already running"。

**plan 智能体范式（2026-08-25 重建）**：计划制定 = 纯构建——`exclude_tools`
写工具黑名单（不碰工作区）+ 智能体级 `plan_writer` 专用工具（唯一写通道——
路径硬约束 `.deeparche/plans/`——realpath 前缀校验）——批准后**提醒用户自行
切换执行智能体**（不自动切换——切换决策权归用户）——计划文件是交接资产。

## 工作区边界与回滚（Workspace & Checkpoint）

### 工作区边界（默认只允许工作区内）

- `file_tools` 路径守卫：resolve + 前缀检查——**工作区外访问默认拒绝**（安全默认）
- **工作区外访问需申请**：配置 `SafetyPolicy` confirm 规则放行特定路径
  （`deeparche.toml [safety]` + `PermissionRule(level="confirm")` → 工具调用需用户确认，见 confirm_request 事件）

### 代码回滚（git 快照仓库，对齐 Kilo Snapshot 服务）

- **原理**：独立快照仓库（`--git-dir .deeparche/snapshot/` + `--work-tree {work_dir}`）——
  用户 `.git`（index/HEAD/stash）**零操作**；用户项目无需是 git 仓库
- **基线**：会话开始记录工作区状态（`SnapshotRepo.baseline()`）
- **检查点**：`/checkpoint` 命令记录（`SnapshotRepo.checkpoint()`）
- **回滚**：`/sessions revert <context|both|files> event <user_event_id>|turn <n>|checkpoint <label>` 恢复代码/上下文
  （`status` 只读、`undo` 按栈条目 scope 撤销）——**默认 turn delta**：
  每轮开始/结束各记录一次完整树（`turns` 条目的 `start`/`end`/`files`/
  `status`），文件回退只按该轮 `start→end` diff 恢复文件组，**不默认
  checkout 完整树**、不跨 gap 合并；`checkpoint` 以 `point.hash` 为目标，
  只恢复其后 complete turns 的 `files` 并集。
  快照缺口（gap）/空 hash/旧 schema = 文件回退**可见失败**
  （0 兼容，不做 nearest/事件派生 fallback）；回退事务先持久化
  `revert_journal`，失败补偿/resume 先恢复或标记。用户自己的修改仅在
  turn delta 覆盖范围内被恢复
- **非 git 环境**：检查点/回滚不可用（提示），会话持久化不受影响
- 归属：`orch/revert.py` + `orch/checkpoint.py`（编排层）；内核零改动

### 多模态媒体能力（2026-08-01 定版，真实端点实测）

- **配置**：`[models."<模型名>"] modalities = ["text", "image", "audio", "video"]`（模型级能力；
  解析链：CLI > 具体模型 > 通配 > 内置 `MODEL_MODALITIES` 能力表 > 保守纯文本）；
  视频参数 `video_fps` / `video_resolution`（MiMo 官方：fps 默认 2 范围 [0.1,10]）
- **双层门控**：模型模态 ∩ 协议模态（`llm/media.py` `PROTOCOL_MODALITIES` 实测表）→
  支持则真媒体块，否则占位文本——非法块永不达 API，上下文永不损坏
- **实测能力矩阵**（2026-08-01 三轮 30 用例真实 MiMo 端点）：
  | 模态 | compatible(/v1) | responses | claude(/anthropic) |
  |------|----------------|-----------|--------------------|
  | 图片 | ✓ image_url | ✓ 仅标准 input_image | ✓ 仅标准 image 块 |
  | 音频 | ✓ input_audio（data 承载 URL/dataURL） | ✗ 400 拒绝 | ✗ 静默忽略（必须门控） |
  | 视频 | ✓ video_url（fps/media_resolution） | ✗ 400 拒绝 | ✗ 静默忽略（必须门控） |
  **等协议/模型厂商扩展支持后**：更新 `PROTOCOL_MODALITIES` 表与对应 wire 构造即可启用
- **媒体传入**：CLI `--image/--audio/--video <路径|URL>`（本地文件自动 base64 编码，
  官方限制 base64 ≤50MB；公网 URL 直传）；输入框路径粘贴检测仅提示不自动注入
- **持久化与切换**：Part 存完整媒体（media_url/media_base64/media_path/mime_type）→
  模型切换后序列化时按新模型重新门控（自动恢复/再次占位）；回滚/快照无损
- **压缩安全**：媒体 base64 不进入摘要请求（`[Attached <mime>: <name>]` 留痕）；
  媒体 token 计入压缩预算（base64 长度保守估算，core 零依赖）
- **缓存安全**：媒体在 user 消息（不在 system 前缀）；同模型同会话序列化确定性；
  模态声明绝不注入 system（防止切换模型破坏前缀缓存）；实测媒体请求缓存命中正常
- **职责**：`core/media.py`（MIME/格式知识，零依赖）→ `llm/media.py`（协议块/门控/估算）
  → `adapter.py`（三协议接入）→ `context.py`（组装）→ `cli/main.py`（入口）

## Verification

Run dependency checks:
```bash
python code/deeparche/scripts/check_dependencies.py   # 层依赖规则（含 api/tui）
python code/deeparche/scripts/check_terminology.py    # 术语一致性（reasoning 统一）
python code/deeparche/scripts/check_feature_tree.py   # 功能实现树漂移检测（生成区与代码一致）
```

Test suites（tests/ 目录——**242 个测试套件 + 21 个检查脚本 = 263 项**全量回归，`run_all_tests.py` / `run_all_tests.ps1` 一键；数字以 `run_all_tests.py` 实测为准——2026-12-30 校准）：
```bash
python code/deeparche/tests/test_api.py               # api 层（展示服务）
python code/deeparche/tests/test_subagent.py          # 子代理
python code/deeparche/tests/test_subagent_persistence.py  # 有状态子代理（9 项）
python code/deeparche/tests/test_loop_unit.py         # 内核循环
# ... 其余套件（imports/functionality/approval/background/agents 等）
```

Import tests:
```python
import deeparche.core.types
import deeparche.llm.adapter
import deeparche.orch.session
import deeparche.product.api
import deeparche.product.cli.main
```

## 底座内部分层（追加：2026-12-16，DEC-000141）

> 本节为追加说明，不改上文任何表/段/生成区（`FEATURE-TREE:START/END` 之间由
> `gen_feature_tree.py` 维护，保持不动）。

```text
Platform Kernel = core / llm：
  纯机制/协议/通用成本基础；零具体产品约定。
Platform Orchestration = orch / builtin：
  面向各种产品的通用会话/编排/通用工具层；可承载通用产品属性
  （session/fork/transcript/cost/checkpoint/subagent 等），
  不属于具体产品；不得含产品路径/配置/策略/动作/UI。
Product = product/*：
  产品化封装与约定（配置/路径/agents/actions/CLI/API/host/channels/UI/migration）；
  可二次封装平台公开接口（DTO/门面/factory 等产品化封装合法），
  不得绕契约直接操作平台物理存储或私有符号。
依赖方向不变：core → llm → orch/builtin → product；平台不得 import product；
协议入口 protocols 只依赖 core，不是内核链路。
```

边界补充：

```text
fork 语义/旧 0.50.10 File 解析/迁移报告/备份/CLI 留 product；
会话存储 schema/事务/FK/WAL/路径/索引/租约/事件投影与 typed fork mutation/
finalize 属平台通用存储能力；SQLite migration import 仅 SQLite（File 不强制）；
产品对平台公开接口的二次封装是正常产品化，不是第二实现。
守卫分层：hard 规则防真实风险；253/151 历史导入符号先 inventory/分类、分批
登记公开契约（soft/ratchet），不一次性硬白名单化。
```

## 会话 writer journal 生命周期（追加：2026-12-20，R1–R3）

> 本节为追加说明，不改生成区（`FEATURE-TREE:START/END` 之间由
> `gen_feature_tree.py` 维护）。

```text
所有权（单一 owner）：
  SessionScope 拥有主会话可写 EventJournal（owner 名 "event_journal"）：
    product/orch/assembly.py: bind_new_session_journal 装配分支登记 closer；
    product/orch/actions/base.py: _rebind_resume_approval 把 resume 新
      Context 的 journal 登记到同一 session scope；
    orch/session_journal.py: ensure_session_journal 负责同 session 幂等、
      不同 session detach/close 旧 journal、失败回滚。
  只读 display journal 由 ProductRuntime 自己持有（_display_journal_obj），
  不是 SessionScope owner，也不与 writer journal 混用。
```

```text
关闭顺序（ProductRuntime.close / SessionLifecycle）：
  subagents/MCP/process/hot-reload
  -> scope.close（含 writer journal closer；逆序执行，审批终态先收）
  -> _close_writer_journal（detach + close 当前 context.event_journal；
     pending 首轮 journal 可能在装配 scope 之外挂载）
  -> display journal close
  -> session_mgr.close
  writer journal 必须先于 display journal / session store 关闭：写租约仍
  有效时 flush，避免 SessionLeaseLost；EventJournal.close 幂等。
```

```text
会话切换 / 工作区重载：
  orch/runtime.py: SessionRuntime._restore 在 rebuild_core 成功后关闭旧
    context journal；ProductRuntime.resume 随后释放旧 writable 租约；
  product/api/runtime.py: 工作区 reload（/cd、/workspace use、
    reload_workspace）在装配提交点关闭旧 components 的 writer journal；
  失败回滚不关闭旧 journal（与旧装配保持事务一致）。
```

```text
删除失败语义（SqliteSessionStore.delete / HarnessService.session.delete）：
  bool 契约不变；目录被占用（Windows WinError 32/5）⇒ busy 告警 + False
  + 目录保留；目标不存在（含重复 delete）⇒ missing 告警 + False；
  其他 OSError / 旁路产物残留 ⇒ io-error 告警 + False。
  HarnessService 对仍被 host 打开的会话返回 session_busy；存储 False ⇒
  session_delete_failed，不谎报成功。
Windows：session.db 在打开态由 writer journal 的 SQLite 连接持有；先
  close 再 delete。删除失败可重试，但根因修复是 writer journal 生命周期；
  WebUI _close_state / UI 重试属于下游加固，不是本层根因修复。
```
