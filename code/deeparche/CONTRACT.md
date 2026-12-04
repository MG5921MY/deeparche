# DeepArche 公共契约清单

> 建立：2026-09-12（底座卓越 A′1）｜ 定位：**底座=core/llm/orch/builtin（零约定）；产品=第一个消费者**
> 纪律：产品只吃契约面（不 import 内部模块）；产品遇契约缺口 → 扩契约，不绕内部。
> 机械保障：`scripts/check_dependencies.py` 的"产品 → 平台契约面"守卫
> （`PRODUCT_PLATFORM_ALLOWED`——清单外 import 即失败）。
>
> 文档索引：
> - 第三方接入（服务/WebUI/批处理）：[docs/integration.md](docs/integration.md)
> - 扩展点指南（工具/hooks/预设/权限/命令/Skills/MCP）：[docs/extending.md](docs/extending.md)
> 分级：
> - **稳定契约**——公共面（教学/第三方/产品均按此使用；改动走版本注释）
> - **实验**——可用但形状可能调整（当前开发期单用户，0.x 无跨版本兼容负担）
> - **内部**——不承诺（下划线/未列名者；产品与第三方不应依赖）
>
> 机器可读面：顶层 `deeparche` 的惰性导出表（`deeparche/__init__._LAZY`）——
> `from deeparche import X` 可达名称即"顶层稳定面并集"。

## 平台·core（内核——零第三方依赖）

- 稳定：`AgentLoop`、`ContextManager`、`ToolRegistry`/`ToolDef`/`CommandDef`/`infer_schema`、
  **`CallGrant`/`CallGrantRegistry`/`get_active_call_grant`（M1.3a）**——
  每次工具调用的运行期可撤销授权（无持久化；取消先 revoke；协作式结果栅栏）、
  `Resource`/`Rule`、`AgentHook`/`HookContext`、`CompactionPolicy`/`LLMSummarizer`/`Summarizer`
  （S3 2026-09-24：`Summarizer` 摘要协议——产品摘要适配器实现该协议；
  0.43.1 起 `SUMMARY_SYSTEM_PROMPT` 为稳定共享摘要契约，产品 Spec 有意复用；
  0.44.4 CMP-2B 起 `collect_stream`/`NoResponseTimeout`/`LLMStreamError`/
  `DEFAULT_NO_RESPONSE_TIMEOUT_S` 同属该稳定面——产品通道 C 的流式收集与
  无响应 inactivity 单源，传输层 SDK/httpx read timeout 执行）、
  `SandboxRunner`/`CapabilitySandboxRunner`/`SubprocessSandbox`/`SandboxRequest`/`SandboxResult`/`create_sandbox`、
  **`EventCursor`/`EventPage`/`WindowCheckpoint`/`EventArchive`/`EventWindowError`/
  `validate_page_limit`（`core.event_window`——有界事件窗口纯契约；Phase 2 展示页
  读取复用，零 IO/零路径）**、
  `Part`/`Turn`/`Usage`/`StreamEvent`、`EnvDetailsFilter`、
  **`run_stream` 逐步 `usage` 事件（W2 2026-09-24）**——每次 LLM 调用
  （`done.usage` 时点）额外产出 `StreamEvent(type="usage", usage=<单次>)`：
  step 级成本/审计的信号（内核只透传实报值，不做成本业务；B++ 2026-10-23
  起 usage 同时内聚进 assistant 事件，展示/成本投影从事件重建，
  **不产出 DisplayEvent**——展示契约零变化）、
  **`sys_request`（B++）**：每次 LLM 调用发送前 `critical=True` 落事件，
  payload 含 `call_id/request_digest/serializer_epoch/prompt_hash/config_hash/
  tools_digest/model/step_index`；写失败不发送；`ACTION_BARRIERS["llm_call"]`
  = `sys_compaction/sys_request`（小表，不替代 `CRITICAL_KINDS`）、
  **`sys_branch`（B3）**：revert + durable 分支坐标合并为单事件，一次
  critical append（失败无半分支）；旧 `sys_revert`/旧 `revert_event_id`
  数据 fail-visible，不迁移/不双读、
  **`sys_compaction`（B5）**：compaction 摘要 + ContextWindowCheckpoint
  合并为单事件，一次 critical append；旧 `sys_context_window` 双事件
  fail-visible，不迁移/不双读、
  **`DEFAULT_RESULT_TRUNCATE_CHARS`/`truncate_result`/`TRUNCATE_SUFFIX`（工具结果预算
  与截断单源——2026-09-13 默认开放；0=禁用）**
- `ContextManager.mark_delivered()`/`reclaim_undelivered(note=...)` +
  `AgentLoop.recycle_enabled`/`recycle_max_per_turn`/`last_abort_reason`
  （**崩溃回收单源——2026-09-14**：被端点拒绝的请求从未送达模型；
  回滚点=上次成功前缀，仅剥离/重写未送达区载荷 + 失败说明入工具结果 +
  有界重发；`DEFAULT_RECYCLE_MAX_PER_TURN=5`（2026-10-19：2 → 5——放宽结果
  截断后单轮内可能多次触顶），0=禁用；
  熔断结束本轮但**不锁会话**——错误终止与用户取消语义分离）
- **请求投影历史清理（PLAN-000073）**：`ContextManager.cleanup_plan` /
  `cleanup_apply` / `cleanup_restore` / `cleanup_status` /
  `cleanup_plan_on_413` / `maybe_auto_cleanup_older_than_turns`
  + `sys_context_cleanup` / `sys_context_restore` 事件
  （规则/目标/字节/占位符持久化；**只作用于 `build_request` 的副本**，
  EventLog/`turns` 原文不变；当前用户回合/当前工具批次硬保护；
  `on_413` 由供应商响应触发且每回合最多重试一次；手动 `/cleanup`；
  **`enabled=false` = 总开关：请求投影不应用任何 active overlay**；
  active plan 仍可 `status`/`restore`，重新启用后恢复生效）
- 实验：事件 `extra` 字段形状；doom-loop 阈值语义；`wait_policy` 扩展；
  **`ProcessSupervisor`/`ProcessRegistry`（常驻进程生命周期；owner 过滤；
  Docker/capability_guard 门禁）**——形状可能调整
- 内部：`_RunFrame`、各模块私有函数/属性

## 平台·llm（协议适配）

- 稳定：`ProtocolAdapter`、`ThinkingConfig`、`SamplingConfig`、`build_adapter`、
  `LLMClient`、`FallbackLLM`、`CostTracker`、`ModelPricing`、
  **`cost_of(usage, model_cost=None)`（W2 2026-09-24）**——**唯一算钱入口**
  （上报 `usage.cost` 优先 → 单价表；未定价 = 0.0 只记 tokens；
  禁止其它模块散落估价）、
  `get_nested`、`parse_compatible_usage`
  - `CostTracker.restore_from(data)`：**会话成本生命周期恢复单源**——
    原地恢复（保持实例身份；内核 usage_sink 绑定该实例），`data={}` = 重置；
  - `CostTracker.from_dict(data)`：**派生/独立视图**用（返回新实例——
    不得用于替换会话中的活跃 tracker）
- 实验：pricing 覆盖规则扩展；**tokens-only 模式（0.6.0 落地）**——未配置定价时只计 tokens
- 内部：各协议内部解析细节

## 平台·orch（通用编排）

- 稳定：`build_agent`/`BuildConfig`/`AgentComponents`、`Session`/`SessionStore`/`FileSessionStore`/`EnvironmentSnapshot`、
  **会话产物条目化（2026-10-13——"一个会话的产物集合"的通用底座能力）**：
  `SessionEntry`（`rel` 相对 `sessions_dir` 的路径 + `path`）、
  `FileSessionStore.session_entries(id)`（**唯一权威**：平台自有格式 + 构造参数
  `extra_entries` 声明的额外产物——**依赖倒置**，平台不解释条目语义、不校验命名）、
  `FileSessionStore.session_files(id)`（= 上者的路径投影，既有语义保留）、
  `copy_session_entries(entries, dst_dir, move=)` / `remove_session_entries(entries, root)`
  （**唯一搬运/清理语义**：sha256 校验 + 不覆盖 + 失败回滚 + `move` 校验全过才删源；
  `rel` 决定落点 ⇒ 目录形态产物跨目录搬运**不摊平**，不同会话同名产物不互撞）、
  `copy_to`（按产物集合搬运——不再只搬扁平文件）、`delete`（产物全清——
  含旧 `<id>.jsonl*` WAL 残留，**仅按文件名清理，不读/不迁移**）、
  `SessionRuntime`/`run_agent_once`/`default_consume`（A′4——会话绑定与无头入口；
  `SessionRuntime.open(..., on_loaded=)` 恢复配方前的可选钩子——2026-09-14）、
  `TurnResult.abort_reason`（错误终止原因——与 `cancelled` 用户取消分离；
  "llm_error"/"recycle_exhausted"/"recycle_disabled"/"recycle_no_payload"/
  "hook_abort"）、`SessionLog.rewrite_tool_result` + 内部事件
  `tool_result_rewrite`（崩溃回收的日志同步通道——主/子代理同源）、
  `build_loop(..., recycle_enabled=, recycle_max_per_turn=)`/`BuildConfig`
  同名两字段（内核接口透传——None=内核默认）、
  `prepare_turn`/`finalize_turn`/`run_turn`、`rebuild_core`、
  **`ensure_session_journal`（P1 Wave 0.5——生产会话装配/首轮/恢复/new 的
  单一 EventJournal attach 入口；无 `sessions_dir` 返回 None，不伪造）**、
  **`DisplayProjector`/`DisplayState`（0.44.4 T3——展示投影：输入 EventLog
  （可选 display view head）→ 展示记录；压缩**不折叠**（压缩前历史仍展示、
  压缩卡片按事件 seq 位置）、revert/reset 只把后段标 `visible=False`；
  模型侧仍只走 `build_messages`）**、
  **`TranscriptRecord`/`TranscriptCache`/`visible_count`/`turn_dicts`
  （Phase B 2026-10-23——事件派生中性转录：`event_id/ts/kind/role/payload/
  visible`；role ∈ user/assistant/tool/control；`TranscriptCache` 是
  DisplayProjector 的**物化缓存**，不是第二内容源）**、
  `make_checker`/`build_rules`、`SubAgentManager`/`SubAgentConfig`
  （`orch/subagent_config.py`；公共面另含
  `merge_model_call_sections`——`[model_calls]` section 级合并单源。
  0.50.0 运行期契约：删除 `model`/`summary_prompt`/`loop_messages`；新增
  `model_calls`、`tool_policy` 与 tools/skills/mcp/hooks 的 `*_mode`；类型唯一
  来源 = agent 预设 `mode="all"`；子代理能力来自自身 effective config，
  父侧 `subagent` 工具 invocation 只有 `only_tools`/`exclude_tools`
  （只收紧、缺省≠[]、不存储、不跨 resume；审批走子代理自身规则，无 granted/
  `checkpoint.tools_grant`）；子实例 scoped registry 同源注入 always-on
  命令层（工具级 invocation 不清命令），全局 + 类型级 MCP 由子实例 loader
  以其独立 manager 启停（builder 不物化 MCP））、
  `StreamSession`（含 `last_round_content`=末轮正文——落盘终稿源；`final_content`
保持跨轮累积展示语义）/`DisplayEvent`/`TYPE_*`/`escape_markup`/`truncate`/`media_capabilities`/`build_media_parts`、
  `load_providers`/`resolve_api_key`/`select_model`/`pricing_for`/`load_cost_presets`、
  `resolve_model_config`/`model_context_limit`、
  **`ModelDescriptor`/`ModalityStatus`/`build_model_descriptor`
  （PROP-000038——展示面模型语义单源：声明模态完整保留 + 逐模态
  available/blocked/unknown 协议状态 + video/sampling/context/output 配置值；
  纯函数、无 I/O，不 import CLI/Display）**、`FileWatcher`
- 实验：`usage_sink` 回调载荷形状（A′2 新增；2026-10-11 扩为 **4 参**：
  `(turn_usage, last_call, elapsed, step_usages)`——`step_usages` = 本轮
  **逐次调用** usage 列表（多轨计费逐次算钱用；线性定价下与累计一次算价
  等价）；注入点：`build_loop(usage_sink=)` / `AgentLoop(usage_sink=)`，
  `copy_from` 自动继承）；service 事件 `extra` 扩展
- 内部：`_RunFrame` 式实现类；`persist`/`messages`/`subagent_*` 的实现函数（调用方应用稳定入口）

## 平台·builtin（通用工具——目录显式）

- 稳定：`register_generic_tools`、`register_file_tools`、`register_shell_tool`、
  `register_skill_tools`、`SkillManager`/`SkillInfo`/`parse_frontmatter`、
  `MCPManager`/`MCPServerConfig`、`register_subagent_tool`、`build_repo_map_for_project`、
  `SearxngProvider`（0.44.0：product 从 `[tools.websearch]` 构造 provider）、
  **`store_preview`/`store_output`（工具输出落盘统一能力——自定义工具接入路径，
  见 docs/extending.md）、`ToolLimits`/`resolve_limit`（工具默认值单源）**
- 稳定（**只读投影面**，W-UI10 2026-09-29 扩）：`file_tools.list_tree`（目录树——
  与 file 工具同 ignore/路径语义，**强制工作区包含**）、`todo_tool.todo_snapshot`
  （任务清单——todo 工具状态单源）。用途：展示层（WebUI dock Files/Plan）以
  **只读投影**消费平台能力，避免"第二套实现"；两个信封（工具/命令面与 API 面）
  共享同一份状态。
- 实验：工具超预算落盘目录（`dump_dir` 显式传入——形状约定；
  原 `shell_dump_dir` 语义泛化更名，覆盖全部内置工具）；
  **`register_process_tools` / `process_start|status|output|stop`（常驻进程；
  owner 隔离；与 shell 共用危险命令检查；Docker/capability_guard 门禁）**
- 稳定（**文本编码保真单源**，PLAN-000371）：`file_io.read_text`/`write_text`/
  `sniff_text`/`normalize_text_encodings`——`[tools.file] text_encodings` 由
  product 解析后传入该纯能力；builtin 不读 TOML、不依赖 product。
- 稳定（**ignore 语义/发现扫描单源**，2026-10-14 扩）：`ignore_rules.load_ignore_rules` /
  `IgnoreRules.is_ignored`（gitignore 语义）——`file_grep`/`file_glob`/`file_list`
  与产品 `code_index` **共享同一份规则**；`repo_map` 与 `code_index` 通过
  `builtin.file_tools.WorkspaceScanPolicy` 共享 skip/ignore/include/exclude/
  no_ignore/max_files 扫描语义。此前 `code_index` 自持一套"目录名跳过"
  ⇒ 第二套扫描语义（同一工作区两个工具看到的内容不一致）。
- 内部：各工具内部实现

## 产品·product（第一个消费者——对"第三个消费者"的承诺）

- 稳定（产品对外面）：`Agent` 门面、**`ProductRuntime`（B3——多前端服务面：
  装配/回合/命令/成本/会话，回调注入零展示依赖；`restore_product_state=True`
  = 续接时应用产品语义恢复——2026-09-14）**、`load_config`/`RuntimeConfig`、`OutputHistory`（`product.cli.history`——
  2026-10-21 由 core.display 迁入，产品 CLI 面）、
  **`product/orch/restore`（恢复计划单源：`build_restore_plan`/
  `apply_llm_settings`/`apply_agent_identity`——/sessions resume、--task、服务面共用）**、
  **`SessionConfig`/`SessionOverrides`/`resolve_session_config`（会话配置解析与
  覆盖——优先级：显式 > 智能体预设 > toml 四层 > 域默认；2026-09-13 重设计；
  含 `[agent] recycle_max_per_turn` 崩溃回收开关——2026-09-14）**、
  `AssemblyConfig`/`assemble_session`、`ProductSessionAssembler`、
  `AgentCatalog`（当前预设目录快照；`refresh`/`resolve`）与
  `discover_presets`/`apply_preset`、
  **agent 预设配置面（0.50.0 Phase 2）**：唯一来源 = 预设目录
  `agent.toml`（内联 `[agents.<name>]` 已删除）；`mode ∈ primary|all`
  （默认 all）；agent 配置不指定 model（运行期 subagent 调用参数仍可
  指定 model/provider）；`[prompts]` **提供即整表覆盖**（不继承缺失键、
  不做 key merge）；`[model_calls]` **section 级精准覆盖**（未提供的
  section 继承全局；section 内不做 key merge；reviewer/summarize/title
  共享该生效的 `SystemModelCallService`——start/`/agent` 切换/子代理自动
  跟随）；tools/
  skills/mcp/hooks 使用主配置 section 形状 + `*_mode`（extend/replace）；
  路径先绝对化再合并、去重。
- `default_safety_checker`、`register_product_tools`、
  `CommandContext`/`register_commands`（`product.api`）、
  `SESSIONS_DIR`（会话数据契约——第三方会话互操作）、
  **`product/orch/session_store`（2026-10-13——会话存储**构造单源** + 会话旁路产物
  **名册**）**：`make_session_store`（全部构造点走它 ⇒ 路径锚 + 旁路产物一次到位）、
  `Sidecar`/`register_sidecar`（**新增会话级产物家族只登记一次**）、
  `fork_sidecars`/`drop_sidecars` ⇒ `/fork`、`/sessions copy`、`/sessions delete`
  三处**零改动**（接入指南 `docs/extending.md` §1.2）
- **Tier 2 低层装配面**：`AssemblyConfig` / `assemble_session` /
  `ProductSessionAssembler` 采用同一导出口径（`deeparche.product` 与
  `deeparche.product.api` 均可取得）：`assemble_session` 是主装配入口，
  `ProductSessionAssembler` 用于自定义/子代理装配；渠道日常入口优先
  `ProductRuntime`。`ProductSessionAssembler` 是主/子代理统一装配器
  （`SubAgentDeps.assembler` 的唯一实现；消费者包括
  `examples/dev/platform/quickstart_kernel.py`、subagent 测试与 API re-export）。
  Tier 2 受支持但不是日常渠道抽象。
  支持策略（OUT-000168）：`ProductSessionAssembler` 是受支持 Tier2 面；
  仓库内消费者为 examples / subagent tests / orch 协议；外部第三方消费者不枚举；
  当前契约存在，但不承诺无限期兼容；**不删除、不降级**。
- 接入文档：`docs/integration.md`（服务面/前端）、`docs/extending.md`（扩展点）
- 内部：`product.orch.*`（产品编排实现——**0.7 收敛**：原"实验"标注撤销，
  模块整体不承诺；**不含上方明确列出的 Tier 2 装配面**，其余公共面以上方
  再导出清单为准）、`product.tools.*`、
  `product.cli.*`、`product.agent` 模块路径
- 机械保障：`scripts/check_dependencies.py` 的"示例契约面"守卫
  （examples 不得 import 产品内部子系统）
- 第一方 CLI import 规则（OUT-000164）：新增 CLI→orch 只能命中
  `tests/test_api_contract.py::CLI_DISPLAY_ORCH_ALLOWLIST`（展示适配）或
  改走 `product.api`；现有 79 条 CLI→orch 是迁移基线，不是稳定契约；
  第三方绕过 API 不阻止，但不保证稳定。

### 服务面细则（ProductRuntime——2026-09-21 批1 收束；**全部以实现为准**）

`tests/test_api_contract.py` 逐行校验本小节可引用块与符号（**文档↔代码一致守卫**）。

```python
from deeparche.product.api import (
    ProductRuntime, CommandContext, command_context_from, register_commands,
)
from deeparche.orch.service import (
    DisplayEvent, TYPE_REASONING, TYPE_REASONING_END, TYPE_TEXT, TYPE_TOOL_CALL,
    TYPE_TOOL_RESULT, TYPE_CONFIRM_REQUEST, TYPE_COMPACTION, TYPE_DONE,
    TYPE_ERROR, TYPE_WARN,
)
```

**展示读取（A4/A7）**：

```text
[display].event_page_size / event_page_cache_pages
  仅 ProductRuntime 展示面（Snapshot/history_page/TranscriptWindow）
[display.commands] default + overrides
  历史/重放的产品展示投影（Snapshot/history_page/CLI replay）
  live 即时命令输出/错误始终显示，不受本策略限制
  EventLog / audit / export 永远完整；模型上下文与 conversation_count 不受影响
Snapshot = 当前唯一契约（无 version/旧格式回退）
Snapshot.transcript = tail（before_cursor/has_more）
完整可见历史 = Snapshot + history_page/export
FileSessionStore.load_window().transcript = orch 内部中性窗口/分支可见投影，
  不是公共完整 transcript；不读取 display 配置；不新增 full/第二读取
```

**构造**（构造即装配——配置/凭证/沙箱/工具/会话）：

```python
ProductRuntime(*, provider=None, model=None, api_key=None, work_dir=None,
               session_id=None, hooks=None, register_tools=None,
               on_confirm=None, sandbox_mode=None, session_overrides=None,
               llm=None, load_env=True, restore_product_state=False,
               agent=None, extra_dirs=None)
```

`llm=` = 注入 LLM 替身（测试/自定义协议）；`load_env=False` 关闭来源层 .env 加载。
`agent=` = 初始智能体预设名（None = 装配默认；未知预设 ValueError）；
`extra_dirs=` = 产品工具源额外目录（传给装配；不是完整装配工厂）。

**回合**：

| 方法 | 语义 |
|------|------|
| `run(task, *, on_confirm=None, on_event=None, emit=None) -> TurnResult` | 同步完整回合（`final_content`/usage）；同时刷新 `last_content` |
| `stream(task, *, on_confirm=None) -> Iterator[DisplayEvent]` | 流式回合（后台线程驱动；消费完即 finalize——消息入库/快照/会话保存） |

**事件**（`DisplayEvent.type`；常量 `TYPE_*` 定义于 `deeparche.orch.service.events`，
展示层唯一事件契约，内容一律不可信）：`reasoning` / `reasoning_end` / `text` /
`tool_call` / `tool_result` / `tool_result_rewrite` / `confirm_request` / `compaction` /
`done` / `error` / `warn`。

**审批回调 `on_confirm`**：`(tool_name, args_display, risk, system_reason,
model_reason) -> "approve" | "deny" | "remember"`；`None` = 拒绝（安全默认）；
`run`/`stream` 可逐次覆盖构造期默认。

**审批事实（M1.2）**：`sys_approval` 请求/决策事件（`session_id/request_id/
call_id/tool_name/args_hash/status`；模型不可见）是审计事实源；决策在
`tool_dispatch` barrier 前 durable。审批总线 `ApprovalRequest/Decision` 与
`audit.log` 均带 `session_id/request_id`，`list_pending(session_id=)` 隔离；
`sys_internal` 永久排除 approval。工具 side-effect/process 另有
`sys_tool_start/sys_tool_end`（outcome applied/not_applied/unknown），
`tool_effect` barrier 前置。

**命令桥**：`execute_command(text, *, ctx=None, **ctx_kwargs) -> bool`（经注册表
`find_command` 分发；命中返回 True）。命令集 = 运行时注册表：

- **业务命令**（`register_commands`——**31 条**）：`/agent`
  `/approval` `/auth` `/cancel` `/cd` `/checkpoint`
  `/checkpoints` `/cleanup` `/compact` `/config` `/cost` `/cost-display` `/decide` `/diff`
  `/fork` `/help` `/max-turns` `/model` `/name` `/new` `/pending`
  `/provider` `/pwd` `/reload` `/revert` `/sandbox` `/save`
  `/sessions`（`list|resume|show|rename|copy|delete`，唯一会话命名空间）
  `/thinking` `/verbose` `/workspace`
  （**清单以 `register_commands` 实测为准**——2026-12-01 校准；
  2026-12-02 P4：`/reload` 收编为全局 always-on 命令，不随
  `product:hot_reload` pack/policy 消失）；
  S4 移除独立 `/resume` 命令（由 `/sessions resume` 取代）。
- **命令错误与默认值（D 系列）**：`/config restore` 备份不存在/非法、
  `/revert` 0 轮/目标不存在、`/revert undo` 非数字/负数/0 均为
  `user_error`（exit 2），不中止 `--exec` batch；`/revert undo` 无参默认 1；
  `/workspace add` 无参默认 `ctx.work_dir`（缺失才回退 cwd）；persistent
  条目 id 跨 `/sessions resume` 稳定（checkpoint 保存 id；缺失/损坏才重生成）。
- **能力命令**（随对应工具族注册，默认 10 条）：`/tools`（通用工具）、`/notices`、
  `/code_index`、`/todo`、`/skills`、`/persistent`、`/mcp`、`/subagent-cancel`、
  `/goal`（**会话级**目标——2026-10-13 校准：状态随会话保存，`/sessions resume` 恢复 ·
  `/fork` 复制 · `/new` 无目标；旧工作区级落点已废弃）、
  `/feishu`（飞书通知目标管理：`targets list|discover|test`；
  `pair <name> <chat|user> [label]|status|cancel`）。
  `/reload [tools|mcp]` 是 **api 全局 always-on 命令**（不属于任何可禁用包；
  无源返回 no sources；不随 `product:hot_reload` pack/policy 消失）。
- **飞书通知工具**（`tools/packs/feishu_notify`）：`feishu_send` /
  `feishu_send_media` / `feishu_targets`；配置唯一来源
  `[tools.feishu_notify]`（含 `targets.*`）；不读顶层 `[feishu]` /
  `[feishu_notify]`，不 import 归档渠道；
- **飞书目标配对**：短 WS 只收 `im.message.receive_v1` 的 `pair <code>`；
  成功后写同层 `.env` + `[tools.feishu_notify.targets.<name>]`；
  单实例锁；不写 InputQueue、不建会话/渠道；
- **REPL 展示层专属**（不在注册表——服务面不提供；**纯呈现/退出，不进审计**）：
  `/exit` `/quit` `/q` `/clear` `/display` `/t`。
  ⚠ 判据（2026-10-17）：**改变运行期可观测状态**的命令必须在注册表
  （`/verbose` `/cost-display` 2026-10-17 自本地分支**收编** ⇒ 走命令单源 +
  自动审计）；此处只留纯呈现/退出类。

**热重载注册事务（2026-12-02 P4）**：公开源仍只有 `tools` / `mcp`；
`user` / `agent:<name>` / `channel:<name>` / `mcp__<server>` 是内部 tool scope。
`tools` 源经 `RegistrationPlan` 同包原子替换 tools+commands+aliases（包删除/
改名由 catalog 退役）；`mcp` 源走 prepare/stage/commit/abort 事务：stage 启动
新连接但不发布，commit 先在 work registry 完成全部注册，全部成功后才停旧/
切 owner/发布；失败 abort 关闭 staged 连接，原运行态与原工具面保持不变。
普通 `aggregate_configs` 保留逐项 partial 诊断（仅非热重载调用）。
预期刷新不产生同名覆盖
warning；真正跨源同名仍可见。当前 agent 声明的同名 server 只保留一个 owner：
global 同名项由 agent 覆盖（让位、旧 owner 清理、warning）；agent→agent
同名切换先停旧 agent owner/session，再启动当前 agent（无 "already
running"）。
`ToolRegistry.replace_scope` 是内核 scope 替换
原语（只替换工具；不得用于绕过包 commands/aliases 替换）。

`command_context(*, emit=None, confirm=None, select=None, render_history=None,
**overrides)` 构造命令上下文；命令执行后经 `sync_from_context(ctx)` 同步
（`/new` `/sessions resume` 等会替换 messages/session/loop——ctx 为唯一真源）。

**命令候选（只读）**：`command_candidates(attachment_id, text, cursor=None) -> dict`
——`/` 命令名与参数候选；命令名/help 来自运行时注册表，子命令/位置/flag/
free_text 由 `CommandDef.grammar`（`core.command_grammar`）声明，handler 与
completion 共用 `parse`/`ParsedArgs`（单一语法源）。返回
`{mode, command, position, prefix, candidates, unknown_command,
token_start, token_end, raw_prefix}`，不写盘。

**Tier2 命令宿主面**：`dispatch_command(ctx, spec, text, *, after_sync=None) -> bool`
——调用方已通过 registry 命中 `spec`；只填 ctx、调用 `run_command`、可选执行
`after_sync`；不查 registry、不捕获展示异常；`after_sync` 异常传播给宿主。
`ProductRuntime.execute_command` 仍是 Tier1 渠道日常入口。

**会话与恢复**：`session_id`（当前会话 id）；`resume(session_id)` 单源恢复
（`SessionRuntime.open`——与 CLI `/sessions resume` 同源）；构造 `session_id=` +
`restore_product_state=True` = 续接并应用产品语义（LLM 设置/预设身份视图/倾向重放；
单源 `product/orch/restore`）；`sessions` 列会话；会话数据落 `SESSIONS_DIR`
（第三方互操作契约）。

**工作区切换（运行期事务化重装配）**：`reload_workspace(target) -> dict`——
序列单源 `product/orch/reload.py`（归一化/信任门禁/幂等）；`ProductRuntime`
在 `_assemble_workspace` 内做运行时事务（失败不改 `work_dir/session/loop/
context/tools/commands/on_confirm`，旧 hot_reload 只在提交时停止）。结果：

| 键 | 语义 |
|----|------|
| `ok` / `work_dir` / `noop` | 门禁与幂等结果 |
| `rebuilt` | 本次**实际重建**的生命周期项：`workspace` / `session` / `commands` / `channel_tools` / `tool_view` / `hot_reload` |
| `not_rebuilt` | 未重建项与原因：`[{item, reason}]`（不猜） |
| `preserved` | 保留的活绑定：`on_confirm` 为 `live`（Display/宿主注入，重装配不重置） |
| `queue` | 面填充：`cleared`（新会话）/ `preserved`（noop/失败） |
| `session_id` | 新会话 id（切工作区 = 新会话） |

**配置来源（只读）**：`config_source() -> {"layer", "directory", "label"}`：
`layer` 为 `local|user|none`；`directory` 为当前来源目录或 `None`；`label` 为
本地级/用户级/内置默认。只读、不写盘、不返回 secret、不暴露 orch `ConfigSource`
对象；调用方据此展示/路由，不据此改变来源优先级。

**配置读写（非交互）**：

| 方法 | 语义 |
|------|------|
| `config_get(key, *, target="deeparche")` | 返回 `{target,key,value}`；默认返回原始值 |
| `config_list(section="", *, target="deeparche")` | 返回 `{target,section,keys}`；不返回值 |
| `config_set(key, value, *, target="deeparche")` | 返回 `{target,key,verified,backup,value}`；value 为原始输入值 |
| `config_unset(key, *, target="deeparche")` | 返回 `{target,key,removed,backup}` |
| `config_backups(*, target="deeparche")` | 返回 `[{name,mtime,size}]`；不含绝对路径 |
| `config_restore(name, *, target="deeparche")` | 只接受备份文件名；返回 `{target,name,verified,pre_backup}`；不返回备份内容 |

`target` **只允许** `deeparche|permissions`（绝对路径/其它值 → ValueError）；
`config_set/unset` 委托 `ConfigManager`，不复制写/备份逻辑；
`config_backups` 不做 retention；`config_restore` **仅 name-only 暴露**，不接受路径。
备份不存在/非法 = `user_error`（exit 2），不中止 `--exec` batch；仅未预期内部
异常才 `internal_error`。

**无明确需求不做遮蔽**：config API 默认返回原始值；没有明确需求不预埋
secret 遮蔽/隐藏/可见性策略。未来如需要，必须另立报告、威胁模型与批准，
不得夹带在修复任务中。

**审批 transport（结构化）**：

| 方法 | 语义 |
|------|------|
| `approval_pending(session_id=None)` | 返回 `{request_id,kind,tool_name,args_display,args_raw,args_hash,risk,system_reason,model_reason,requester,session_id,call_id,created_at,timeout_s,default_on_timeout}`；不含 work_dir/绝对路径 |
| `approval_decide(request_id, word, *, agent_id="")` | 返回 `{request_id,accepted,decision,reason,decider}`；复用 bus/relay 决策单源 |

- pending/bus 的 owner 仍是 `product/orch`；API 只是 `FileApprovalBus` 的结构化投影；
- `agent_id` 非空走 `decide_as_agent`（同源禁止由 relay/bus 单源判断）；
- 不新增 approval 工具；
- **不做 secret 遮蔽/redacted/敏感字段名单**；DTO 保留 `args_raw`。

**其余公开成员**：属性 `loop` / `context` / `session` / `tools` / `master_tools` /
`cost_tracker` / `messages_log`（`tools` = 当前 agent scoped registry——唯一
能力/命令消费源；`master_tools` = 定义池/诊断，不参与消费）；`cost_summary(context_window=None)` /
`cost_full(context_window=None)`；`close()`（保存会话）。

### 输入队列契约（InputQueue——批4 2026-09-22）

**服务面输入的唯一业务入口**（路径单一；实现 `product/orch/input_queue.py`——
产品内部模块，第三方经 `ProductRuntime` 使用）：

| 项 | 契约 |
|----|------|
| 类型 `kind` | `"user_text"`（用户文本→驱动一轮）/ `"command"`（`/命令`→既有命令桥）/ `"confirm"`（审批回复——控制）/ `"cancel"`（取消——控制） |
| `source` | **必填**（`"cli"` / `"api"` / 未来 `"webui"`…）——入队/消费可追溯（审计回调 `on_event`） |
| 串行策略 | 业务消息（user_text/command）**FIFO 排队**；单会话同一时刻最多一条在消费；深度上限 `max_depth`（默认 64）超限 → **拒绝**（`EnqueueResult.accepted=False` + 可见 error——不静默丢弃） |
| 控制消息 | `confirm`/`cancel` **即时派发**（不入队——进行中回合的延续，排在队尾会死锁）；仍在同一入口（`enqueue`） |
| 禁止 | 工具/模型向队列塞 `confirm` 或伪造 `user_text`（无工具 API）；`confirm` payload 仅由批准交互（展示层）构造 |

服务面用法（`ProductRuntime`）：

```python
r = rt.submit("command", {"text": "/cost"}, source="webui")   # → EnqueueResult
rt.input_queue.process_until(r.item_id)                       # 消费自己的那条
rt.cancel()                                                   # 取消当前回合（loop.cancel）
```

`run()`/`stream()` 内部即“入队 + 消费自己那条”（行为与原先一致）；`stream()`
的 enqueue 在调用方线程（FIFO 顺序确定）。缓存：纯运行期对象——不改
system/tools 字节。

**队列编辑（WUI4/WUI6）**：`queue_pending`/`queue_update`/`queue_remove`/
`queue_clear` 仅作用于 **pending 业务项**；`in_flight` 不可改/删/清空；
observer attachment 写拒绝（`PermissionDenied`）；空文本拒绝。清空保留
in_flight，FIFO/控制消息语义不变。

### 清单包契约（Manifest Pack——批 C1 2026-09-22）

**声明式资产清单的唯一解析/校验入口**（路径单一；实现
`product/manifest/loader.py::load_manifest`——产品内部模块）：

| 项 | 契约 |
|----|------|
| 形态 | `<包目录>/<kind>.toml` + 实现/资源（清单文件名 = kind——`tool`/`agent`/`channel`） |
| 字段 | `name`（缺省 = 目录名；**声明非法即失败**——不静默回退）/ `description`（缺省 ""）/ `entry`（kind=tool 必填：`"路径.py:函数名"`，相对清单目录；**文件存在性由加载步骤校验**——`enabled=false` 的包可跳过）/ `enabled`（缺省 true；非布尔 → 失败） |
| `[tool].prefix` | 布尔，缺省 `false`：`false` 时 `tools` 是最终 flat public name；`true` 时 `tools` 是 local name，最终注册名由 product 拼为 `namespace__local`；内部 pack 不得使用 `true` |
| kind 专属节 | `[tool]`/`[agent]`/`[channel]` 扩展字段**原样**交调用方（加载器不解释——如 agent 的 `mode`/兄弟节 `[tools]`/`[hooks]`） |
| 校验 | 坏 TOML / 缺节（kind 要求时）/ 字段非法 / entry 不可解析 → `ManifestError`（`ValueError` 子类——**fail-visible**） |
| name≡目录名 | **策略**由调用方声明（`name_must_equal_dir`）：产品包=True（固定命名空间）；用户工具包=False（分发拷贝即用） |
| 边界 | 只做解析+校验+对象化——不 import 实现、不执行业务、不扫目录（发现归 `product/manifest/discover.py`——批 C2） |

已迁入（同一实现，行为不变）：用户工具（`[tools] paths`）、产品工具包
（`packs/*/tool.toml`）、智能体预设（`agent.toml`——解析失败仍**告警+
跳过**，这是发现策略的容错，不是解析差异）。缓存：静态装配期解析，
运行期零调用。

**发现规则**（`product/manifest/discover.py::discover_manifests`——批 C2）：

- 扫描对象 = `<根>/<包目录>/<kind>.toml`（一层、`sorted`）；**无清单入口的
  目录一律不发现**（用户裸 `.py` 永不自动加载——REJECT 边界）；
- 扫描根**有序**（高优先级在前）：项目锚定 → 显式声明 → 用户级 → 产品内置；
  同 `name` 首个胜出（低者被覆盖——`warn_shadowed` 可开告警）；同一包目录
  出现在多个根 → 去重；
- `enabled=false` → 跳过（stderr 可见）；解析失败：`on_error="warn"` 可见
  跳过（发现容错）/ `"raise"` 上抛（产品资产 fail-visible——packs 用此态）。

### 渠道模型（product/channels——2026-11-12 同步）

**渠道 = 与会话双向交互的入口 + 回流展示能力**（实现
`product/channels/{contract,builtin,registry,launcher}.py`——产品内部模块；
`product/orch/channels.py` 已删除，无兼容 shim）：

| 项 | 契约 |
|----|------|
| 内置渠道 | **CLI**（`name="cli"` / `source="cli"` / `kind="builtin-channel"`）——产品**预注册**、默认开、**不靠用户 toml**；运行时 = 现有交互 REPL |
| 内置渠道 | **WebUI**（`name="webui"` / `source="webui"`——批 D1）——本地回环最小会话面；用户文本/命令/确认经同一 `InputQueue`（`source="webui"`）；**非公网产品面**（无鉴权/无多租户——文档写明）。**2026-10-01**：其**展示层实现已封存归档**（`code/archived/webui/`——DSH 宿主提供对话界面），**渠道身份保留**（`source` 是服务面入队标签，与展示层实现解耦；本行只声明渠道契约，不含运行时入口） |
| 内部测试渠道（已归档） | **webui-test**（`name="webui-test"` / `source="webui-test"` / `kind="manifest"`）——**internal-only test channel**，**2026-11-12 已归档到 `code/archived/webui_test/`**（含 `channel.toml` / `entry.py` / `display.py` / `ui.html` / `tools`；测试在 `code/archived/webui_test/tests/`）。归档后 active `ChannelRegistry` **不再发现**该渠道（产品 packs 根无该包），**不进发行**（`dist.toml` 无对应 active 源）。归档前用途：loopback HTTP 大号 CLI，验证**输入 / 输出 / SSE 增量 / 审批 / 队列 CRUD / 渠道作用域工具 / 停止服务**；能力声明按归档时实际行为：`text` / `stream` / `approval_modal` / `queue_edit` = true，`tool_select` = false，不提供第二工具执行入口。恢复步骤见 `code/archived/webui_test/RESTORE.md` |
| 可插拔渠道 | `channel.toml`（`kind="manifest"`）——统一清单发现（根表同 agents：项目锚定 `.deeparche/channels` → `[channels] directories` → 用户级）；`source` 缺省 = 包名，可 `[channel] source` 声明 |
| source 对齐 | 渠道 `source` 即 `InputQueue.enqueue(source=…)` 的取值（active：`"cli"`/`"api"`/`"webui"`；`"webui-test"` 随渠道归档保留为历史标签，不再由 active 渠道产生）——**单源**（CLI 侧引用 `channels.BUILTIN_CLI_SOURCE`，不再裸字面量） |
| 装配入口 | `ChannelLauncher.activate(descriptor|name, config, approval_presenter, can_decide)`：只解析声明、import entry 工厂、构造 Display 并 start/stop；不代理 session/queue/approval/event/tool 业务。非 CLI 宿主的生命周期单源在 `product/host/runtime_host.py::launch_host(options, registry=...)`：终端 Ctrl+C / UI shutdown / 错误只 `request_stop`，由 host 主线程执行 `launcher.stop(display)` 与有界 `runtime.close()`；Windows console processed 模式由 daemon guard 维护 |
| 边界 | 只登记声明与装配入口——不写回合逻辑、不复制队列/审批；出站通知（feishu_send 等）是 **tool.toml** 工具，不是渠道；飞书入站渠道已归档（归档目录不维护） |
| 渠道作用域工具 | `channel.toml [channel].tools`（相对 channel.toml 的 pack 根）→ `ChannelLauncher.activate` 调 `ProductRuntime.install_channel_tools`；复用 `product/tools` 的统一 pack 链（discover/manifest/registrar/RegistrationPlan），`ToolDef.scope="channel:<name>"`，注册进 master 并并入当前 `loop.tools` 视图；`/agent`、`/sessions resume`、`/cd` 重建视图后重新并入；`stop` 调 `uninstall_channel_tools` 卸载。有 tools 但 API 不支持 ⇒ `ChannelLaunchError`（fail-visible） |
| 渠道工具 API | `install_channel_tools(channel_name, tool_root, tools_config=None) -> list[str]` / `uninstall_channel_tools(channel_name) -> None`：引用计数属于**同一 ProductRuntime**——跨 `ChannelLauncher` 实例（如 controller/observer 各自 launcher）重复 install 也只增计数，归零才从 master 与当前视图卸载；`ChannelLauncher.stop` 只回滚本实例激活期装载 |

渠道层运行时仍共用同一 `InputQueue` / 审批 / EventLog（`source` 是入队标签）；
渠道不建立第二套 session/queue/approval/event/tool 业务真相。

## 演进策略（开发期）

1. 破坏性调整：只在 minor 版本（0.x → 0.y），版本注释写明迁移（本清单同步更新）。
2. 新增：优先加为"实验"，稳定后再上提。
3. 守卫：`check_dependencies.py` 管层间依赖；B4 增补"product → 平台契约面"检查。

**Command surface parser（OUT-000316）**：平台侧 `builtin.command_surface`
负责 tree-sitter Bash/PowerShell 解析并产出 core 的 `CommandSurface`；产品
`[permissions].unobservable` 分离“不可完整观察”与授权（`continue` 默认 /
`approval` / `deny`）。parser 产出 observation/opaque/raw，不裁决；产品
审批层只注入 parser + policy 回调（`product/orch/approval.py` 依赖
`builtin.command_surface` 与 `core.environment` 取当前 shell 名），
不把产品策略放入 core，也不让 approval 直接依赖树语法。

**Approval port/pending/outbox（M1.2c）**：core 的 `ApprovalPort` 只有
`request(...) -> ApprovalTicket` / `resolve(ticket, decision) -> ApprovalOutcome`；
ticket 的 `request_id/call_id/args_hash` 只生成一次，loop 不自行 append
`sys_approval`，无 port 时 ask fail-closed。产品 `ScopedApprovalPending` 是唯一
terminal 写者（`request` 写 requested + `tool_dispatch` barrier；`resolve` 按
`request_id + status` 幂等，approved/denied/timeout/cancelled 保真），pending
由 `SessionScope` 拥有（父/子/兄弟隔离）；`scope.close` 仅收口本 scope。
`FileApprovalBus` 是 transport；其决策/超时/取消写
`approvals/outbox/<session>.jsonl`（append+fsync），有 context 时按
`request_id/status` 幂等 drain 成 `sys_approval`（缺 requested 先补），无
context 时保留到下次 drain——outbox 不是第二权威，不得 audit-only。

**Resume approval 重绑（M1.2d）**：`/sessions resume` 重建 loop/context 时，从**新
SessionScope** 新建 `ScopedApprovalPending`（新 session/work_dir/context/bus），
绑定 `context.approval_port` + `loop.approval`；不得复制旧 loop 的 service。
旧 service 先 close，旧 loop/context 的 port 置空；新 scope close 只收口新
pending，不波及旧会话。无 scope/context 的降级 resume 不创建 port，ask
继续 fail-closed。

**New/fork approval 重绑（M1.2e）**：`/new` 用新 session id + 新 root
SessionScope/service，绑定 new context/loop；`/fork` 用新 session id + 新
root scope/service，绑定同一 context/loop；两者旧 service 先 close、旧
loop/context 的 port 置空（同对象时由新 service 覆盖），默认不复制旧
pending。`FileApprovalBus` request/decision、`sys_approval.session_id` 与
audit.log 均使用新 session；新 scope close 只收口新 pending，不波及旧
会话。

**Fork EventJournal 单源（M1.2f）**：`/fork` 语义 = 保留历史分叉。旧
`events.jsonl`（含轮转段）按内存事件逐条复制到新 session 的新 journal，
`event_id/seq/kind/payload/ts` 不变；随后 `detach` 旧 journal、`attach`
新 journal，所有新事件只写新 session，旧 journal flush 后关闭。新
session 的 `session.json` 在 journal 就位后写；旧 session 索引/事件不变。
无 store/旧 journal 的系统为纯内存，不得用“新 session id + 旧 journal”。

**CallLease / 资源托管 / watchdog（M1.3b）**：`CallGrant` 只授权；`CallLease`
只负责本次调用的资源/生命周期，二者分离且不持久化。SessionScope 拥有
`call_leases`；close 先 revoke 本 scope grants，再关闭本 scope leases
（进程树最先），父/子/兄弟隔离。lease 状态 active→closing→closed；
`close/complete` 幂等，cleanup 失败记录 `cleanup_failures` 不伪装成功。
每 scope 的 bounded watchdog 以 deadline/ping 判定超时：标记 timeout，
revoke grant、close lease；worker 未结束记 leaked/unknown，不硬杀线程、
不自动重试，迟到结果由 grant/lease 栅栏丢弃。工具 `execute_parallel` 把
长工具（executes_code/background/声明式 cancel）与短工具分入独立有界
worker 池，保持结果顺序。后台工具 start/end 使用 `sys_tool_start/end`
同一 schema；子代理后台任务绑定父 scope 的 grant/lease，结果注入前检查。
审批 scope close 通过同一 service/bus 唤醒等待者，终态 cancelled，不写
第二终态。

**P6.1 ToolHost（进程工具）**：`ToolDef.run_mode ∈ inline|process`；有
`process_entry` 默认 process（无 entry 显式 process 注册失败）；process 拒绝
闭包/局部 fn。每次调用启动一个 `sys.executable -m
deeparche.core.tool_worker module:func`，stdin 一行 JSON 参数，stdout
只允许一行 JSON `{text,error_code?,outcome?}`；stderr 日志。复用
`core.process` containment（Job/进程组/taskkill）杀进程树；非 JSON/多行
stdout 为结构化协议错误。ToolHost 每次调用绑定 CallGrant/CallLease，
进程句柄注册 cleanup；超时/取消/scope close 先 revoke → 杀树 → 收 lease；
迟到结果丢弃，kill 失败不伪装 reaped。独立进程工具的 start/end 走
`sys_tool_start/end`；background+process 同一 grant/lease/start/end。

**Process tool IPC v1**：stdin/stdout 固定为 **UTF-8 JSON Lines 字节流**
（stdin 一行 JSON 参数；stdout 恰好一行 JSON `{text,error_code?,outcome?}`）；
stderr 仅诊断，不参与结果。非 UTF-8 / 非 JSON / 多行 stdout ⇒ `TOOL_CRASH`；
不做 GBK/latin-1/replace 回退，也不依赖 `PYTHONIOENCODING`。

**P6.2 Supervisor v1（2026-10-25）**：本地 Supervisor 仅托管一个 child
agent host；`product.cli.main --supervise` 包装既有 `--task`/`/sessions resume`，
不新增第二条任务执行路径。父通过 `core.process` containment/进程树收口
child 与 ToolHost workers；心跳文件由 `run_turn` 刷新（LLM/工具/审批等待
期间），父超时判 hang、exit 判 crash。故障后按预算/指数退避/jitter 重启
`--exec "/sessions resume all <session>"`（不带 task），不自动重放未完成 turn/工具；
预算耗尽熔断并写 supervisor JSONL。状态/心跳不进模型上下文。

**P6.2b Heartbeat 生命周期（2026-10-25）**：`run_turn` 是 wrapper，heartbeat
在 `finally` stop/join；Heartbeat stop 后 `closed`、beat 返回 False、不可
复活，join 超时可见。旧 heartbeat 不得继续写 ts 掩盖后续 hang。真实
`--supervise --task` E2E 尚未通过，见 TODO；fake child 通过不等于真实
supervisor 稳定。
