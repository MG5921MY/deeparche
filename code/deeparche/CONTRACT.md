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
  0.54.0 C2：成功结果统一为 `SummaryResult`（正文 + `schema_status` =
  `exact`/`soft_fallback`；hard invalid 仍返回 None/fail-closed）；
  0.43.1 起 `SUMMARY_SYSTEM_PROMPT` 为稳定共享摘要契约，产品 Spec 有意复用；
  0.44.4 CMP-2B 起 `collect_stream`/`NoResponseTimeout`/`LLMStreamError`/
  `DEFAULT_NO_RESPONSE_TIMEOUT_S` 同属该稳定面——产品通道 C 的流式收集与
  无响应 inactivity 单源，传输层 SDK/httpx read timeout 执行）、
  `SandboxRunner`/`CapabilitySandboxRunner`/`SubprocessSandbox`/`SandboxRequest`/`SandboxResult`/`create_sandbox`、
  **`EventCursor`/`EventPage`/`WindowCheckpoint`/`EventArchive`/`EventWindowError`/
  `validate_page_limit`（`core.event_window`——有界事件窗口纯契约；Phase 2 展示页
  读取复用，零 IO/零路径）**、
  **`FileLock`/`FileLockError`/`FileLockTimeout`/`try_lock`/`unlock`（`core.file_lock`——
  跨进程 OS 锁原语单源；session 租约、输入历史与工作区能力快照（work_dir 级
  共享状态）共用，锁文件存在不代表占用）**、
  `Part`/`Turn`/`Usage`/`StreamEvent`、`EnvDetailsFilter`、
  **`run_stream` 逐步 `usage` 事件（W2 2026-09-24）**——每次 LLM 调用
  （`done.usage` 时点）额外产出 `StreamEvent(type="usage", usage=<单次>)`：
  step 级成本/审计的信号（内核只透传实报值，不做成本业务；B++ 2026-10-23
  起 usage 同时内聚进 assistant 事件，展示/成本投影从事件重建，
  **不产出 DisplayEvent**——展示契约零变化）、
  **`step_ready`（G1-G3 2026-12-13）**——assistant 事件 durable 后由
  core 产出 `StreamEvent(type="step_ready")`（**仅当该事件带来新的
  step usage**；无新 step 的终态/取消 partial 不发——结束/取消由 `done`
  + `cost.steps` 表达，不复制既有 step），orch converter 转为
  `DisplayEvent(type=TYPE_STEP_READY)`（不得丢弃）：字段
  `step_id` / `step_index` / `assistant_event_id` / `turn_id` + `usage`；
  `usage` 是该 step 的**单次调用**口径（terminal 即 `last_call_usage`，
  绝不使用轮累计 `total_usage`）；`turn_id` = 终态 assistant event_id
  （中间 tool_calls / 未终态为 None）；**不携带 cost/pricing**——它只是
  通知引用，step 成本真源是产品层 `cost.steps` / `StepCostView`
  （`product/orch/cost_view.py`，由 EventLog `step_usages`/`step_pricing`
  单一派生，复用 llm 通用计费原语；不新增成本事件/账本）、
  **`sys_request`（B++）**：每次 LLM 调用发送前 `critical=True` 落事件，
  payload 含 `call_id/request_digest/serializer_epoch/prompt_hash/config_hash/
  tools_digest/model/step_index`；写失败不发送；`ACTION_BARRIERS["llm_call"]`
  = `sys_compaction/sys_request`（小表，不替代 `CRITICAL_KINDS`）、
  **`sys_branch`（B3）**：revert + durable 分支坐标合并为单事件，一次
  critical append（失败无半分支）；字段语义：
  `target_event_id`/`target_seq` = 实际 cut boundary（最后保留事件，供投影
  与分支重建）；`target_user_event_id`/`target_user_seq` = selected user
  turn start（仅 event/turn 回退写入；checkpoint/undo 为 None/0；旧 branch
  缺该可选字段仍按 `target_event_id` 投影，不迁移/不伪造 selected）；
  旧 `sys_revert`/旧 `revert_event_id`
  数据 fail-visible，不迁移/不双读、
  **`sys_compaction`（B5）**：compaction 摘要 + ContextWindowCheckpoint
  合并为单事件，一次 critical append；C2 起 payload 同带
  `schema_status`（`exact`/`soft_fallback`；soft 保留原文、不补段），
  下一上下文摘要 turn 暴露同值；旧 `sys_context_window` 双事件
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

- 稳定：`build_agent`/`BuildConfig`/`AgentComponents`、`Session`/`SessionStore`/`FileSessionStore`/`SqliteSessionStore`/`EventJournalPort`/`EnvironmentSnapshot`、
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

### 会话存储端口与字段权威（PLAN-000446 Phase 0.5/1——2026-12-14/15）

> Phase 0.5 定死**存储端口 + 字段权威 + 写入协议**；Phase 1 已实现
> `SqliteSessionStore` / SQLite 事件端口 / `session.meta.json` + `session.db`
> schema（`orch/sqlite_session.py`）。Phase 2 已把 product 默认 factory
> （`make_session_store`）切到 SQLite；Phase 3 提供随版本分发的 0.50.10
> 显式迁移脚本（产品迁移管理面 `product/migrations/session_storage.py`；
> 控制台入口 `deeparche-migrate-sessions` /
> `python -m deeparche.product.migrations.session_storage`；平台 `orch`
> 不保留 0.50.10 迁移模块）。
> 运行时对旧 File 目录 fail-visible（提示运行迁移脚本），不做自动兼容读取、
> 不在启动路径自动迁移、不双写。

**端口（唯一事件入口）**

```text
SessionStore（orch.session——metadata/discovery/lifecycle）
  + open_journal(session_id, *, read_only=False, lease=None)
      -> EventJournalPort
  + session_entries / session_files / copy_to / delete / reserve_sid /
    set_name / update_checkpoint / acquire_writer / release_writer /
    writer_lease / load_detail / load_window / load_window_at /
    recover_window / clone_session_storage(source_id, target_id, *,
      through_seq=None) -> CloneStorageResult

EventJournalPort（orch.event_journal——append-only 事件日志）
  append / append_many / flush / close
  iter_events / iter_events_by_kinds / count_events_by_kinds /
  page_user_turn_targets_before / seqs_by_ids / page_before / page_after /
  get_event
  earliest_seq / latest_seq / latest_seq_of_kind / latest_event_ts
  ensure_index / rebuild_index / normalize_torn_tail / repair_dangling /
  sync_existing
```

```text
product / runtime / 第三方存储消费者：
  不得直接 import/构造 concrete `EventJournal`；
  只经 SessionStore.open_journal(...) 获取 EventJournalPort。
FileSessionStore：
  保留为平台 File 后端，实现同一 SessionStore/EventJournalPort 端口，
  与 SqliteSessionStore 共享合同测试（tests/test_session_store_contract.py）。
SqliteSessionStore（orch/sqlite_session.py——Phase 1 实现 / Phase 2 产品默认）：
  每会话 session.db 内容真源 + session.meta.json A 类 cache；
  product runtime/session/CLI/API 统一经 SessionStore/EventJournalPort；
  旧 0.50.10 File 目录 ⇒ fail-visible（提示运行迁移脚本），不自动迁移；
  FileSessionStore 保留为平台 File 后端，不因产品默认选择而删除。
无 workspace session-index 树 / 无 index_refresh API：
  工作区发现 = 扫描 sessions/ 目录；A 类 cache 缺失时单会话从 DB 重建。
```

**A-E 字段分类与逻辑权威**

| 类 | 内容（覆盖当前 session.json 全部字段） | 逻辑落点 | 权威 | 说明 |
|---|---|---|---|---|
| A 发现缓存 | `session_id` / `name` / `role` / 身份标签（`agent_kind`/`parent`/`root`/`depth`/`agent`）/ `fork_*` / `created_at` / `last_active` / `message_count` / `count_is_estimate` | `session.meta.json` | **派生 cache**，权威在 DB `session_meta` | 固定小体积、原子替换、可丢失/可重建；只服务 list/discovery |
| B 会话状态 | `system_prompt` / `system_spec` / `checkpoint`（`workspace_context`/`baseline`/身份/fork 来源/`model`/`provider`/`thinking_effort`/`persistent`/`turns`/`title_attempted`/`revert_stack`/`usage_ledger` 等）/ `workspace_context` | `session.db.session_state` | DB | 有界但**只为打开会话需要**；不进 meta、不进 list |
| C 追加内容 | events：`seq` / `event_id` / `kind` / `payload` / `ts`（未来 DB 列可含 `created_at`/`turn_id`） | `session.db.events` | DB | 唯一内容真源；append-only 语义；事件 id/seq 不丢 |
| D 派生投影 | `cost_data`（含 turn cost）/ `events.jsonl.index` / window / compaction / branch / epoch / messages/parts / 其他读取索引（含 `idx_events_kind_seq`、`idx_events_user_target_seq`） | `session.db` 派生表 | 由 C 重建 | 可重建；**不冒充第二内容真源**；不进 meta |
| E 附件/大对象 | 对话附件（含 `attachments/uploads/`）、工具大结果、二进制 | `attachments/` 文件 | 文件 | 不塞 DB/meta；DB/meta 只放引用 |

```text
旧 session.json 字段映射：
  format/schema_version -> 存储格式自身版本（不属于 A-E 业务字段）
  meta.*                -> A（身份/fork 字段从 checkpoint/fork 块派生到 A）
  system_prompt/spec    -> B（不因“不增长”塞 meta）
  checkpoint            -> B（身份/fork 来源字段同时投影到 A）
  cost_data             -> D（当前 52MB 主体；从 events 可重建）
  fork 块               -> A（discovery 摘要）+ B（完整来源状态）
  events.jsonl.index    -> D（派生索引）
  <sid>/.state/ / attachments/uploads -> E（文件，生命周期由产物集合/名册携带）
```

**Phase 1 SQLite schema（session.db——stdlib sqlite3，`PRAGMA user_version=1`）**

```text
session_meta（A 权威）：
  session_id PK / name / role / agent_kind / parent_session_id /
  root_session_id / depth / agent / fork_parent_session_id /
  fork_root_session_id / forked_from_event_id / forked_at_seq / fork_name /
  created_at REAL / last_active REAL / message_count /
  count_is_estimate INTEGER(bool)
session_state（B）：
  session_id PK FK session_meta / system_prompt /
  system_spec_json (NULL=无 spec) / checkpoint_json
session_derived（D）：
  session_id PK FK session_meta / cost_data_json（cost 派生缓存，可重建）
events（C，append-only）：
  seq INTEGER PK / event_id UNIQUE / kind / payload_json /
  created_at（事件 ts ISO 串）/ turn_id（payload.turn.event_id，审计列）
索引/视图（D 查询面，随事件事务维护）：
  idx_events_kind_seq(events.kind, seq)
  window_events = sys_compaction / branch_events = sys_branch /
  epoch_events = epoch
```

```text
session.meta.json（A cache；原子替换，固定小体积）：
  format="session-meta" / schema_version=1 +
  session_meta 行全字段投影（不含 cost_data/system/checkpoint/events）。
  权威始终是 session.db.session_meta；cache 可丢失/可重建；
  list 优先只读 cache，缺失/坏时单会话从 DB 重建（不写盘、不建索引树）。
```

**唯一权威与写入协议（SQLite 默认后端）**

```text
session.db = 所有 durable 状态的唯一权威
             （session_meta / session_state / events / 派生投影）。
session.meta.json = A 类 discovery cache：从 DB session_meta 派生，
             可丢失/可重建，不是内容或元数据双真相。

创建：
  DB transaction(session_meta + session_state) -> COMMIT
  -> 从 DB 重建 session.meta.json（原子替换）
  -> meta 写失败：DB 仍有效；cache 待修复（下次 open/list 重建）。

事件/回合：
  DB transaction(events + meta 摘要 + 派生索引) -> COMMIT
  -> 刷新 session.meta.json
  -> meta 刷新失败不回滚事件；cache stale，下次 open/repair 重建。

rename / fork / 身份修改：
  DB transaction 更新 session_meta/state -> COMMIT -> 原子刷新 meta。

checkpoint / system / cost：
  只写 DB state/derived；不触碰 session.json/meta（除非 A 类摘要变化）。

session.open：
  以 DB 为权威；校验/修复 meta cache；不得用 meta 作为内容真源。

session.list：
  扫描 sessions/ + 读 meta cache；cache 缺失/坏时单会话从 DB 重建；
  不读 events/cost，不建 workspace index；稳定排序键 =
  (命名优先, last_active 倒序, session_id 升序 tie-break)；
  正整数 limit（默认 50、上限 500）+ keyset 不透明 cursor（绑定工作区/视图，
  非法或跨作用域 fail-visible；追加/排序变化不重复返回已翻页对象，新插入在
  游标之前的对象不会回填到已翻页的旧游标页）。

失败恢复：
  禁止 JSON 与 DB 双写同为真相；禁止以 meta 独立接受业务写；
  DB commit 失败不得留下半写；meta 短暂 stale 只影响 list 展示。
```

```text
FileSessionStore 的物理格式是 backend-local（events.jsonl + session.json）：
  它实现同一端口/合同测试，但产品默认路径不使用它读取 0.50.10 旧目录；
  旧目录迁移由随版本分发的静态脚本读取 File 格式并转换为新 SQLite 存储
  （Phase 3；不在启动路径自动迁移，不做运行时旧格式兼容）。
```

**平台存储克隆原语（PLAN-000449 Phase 1——2026-12-15）**

```text
SessionStore.clone_session_storage(source_id, target_id, *,
                                   through_seq=None) -> CloneStorageResult
  CloneStorageResult（仅诊断字段，不泄漏内部对象/路径）：
    source_id / target_id / through_seq / events_copied / max_seq /
    schema_version / source_head / size_bytes

through_seq=None（head）：
  - SQLite：一致性 SQLite backup -> staging session.db（完整复制
    session_meta/session_state/session_derived/events 全部行/索引/视图/
    schema/user_version；禁止裸拷活跃 DB+WAL）；
  - File：复制当前格式完整结构 events.jsonl +（存在时的）session.json；
  - 不复制 session.meta.json（SQLite A cache）/attachments/sidecars/extra_entries/
    .locks/supervisor/派生索引；源只读；不写源 meta/lease。

through_seq=int（prefix，>=0）：
  - SQLite：在 staging 按平台单源 _SCHEMA_SQL 建当前 schema/索引/视图/
    user_version；只读 ATTACH source；`INSERT INTO events SELECT ... WHERE seq
    <= through_seq ORDER BY seq` 原样复制 raw 行（payload_json 字节不变，
    不经过 Python JSON decode/encode；不复制 >N 事件；不复制 tail/free pages）；
    不复制 session_meta/session_state/session_derived（目标行数=0）；空 prefix
    （through_seq=0 或小于首条）复制 0 事件；through_seq>=末条复制全部事件；
  - File：同语义仅写 events.jsonl（raw 行字节保留、seq<=N 按 seq 升序；
    不复制 session.json）；空 prefix 为空文件；
  - 负/bool/非 int through_seq -> ValueError fail-visible；非法 source/target
    id（空/路径遍历/非法路径字符）-> ValueError；缺失源 -> FileNotFoundError；
    目标已存在 -> FileExistsError（不覆盖）；旧格式/损坏 schema ->
    SessionIndexUnsupported；产物校验失败 -> SessionCloneError。

staging / 原子 / 失败清理 / 可见性：
  - 目标在 sessions_dir 外同卷隐藏 staging 目录构建并校验 schema/索引/外键/
    计数/prefix 边界；成功后原子目录落位到 target；失败删除 staging（及已发布
    目标），不留半套；
  - prefix 产物仅 schema+events（SQLite）或 events.jsonl（File），不是完整会话；
    调用方必须在不可被 list/scan/runtime 看见的 staging 位置/事务内补齐全部
    目标状态行（SQLite 经 save_index 写 session_meta/session_state/
    session_derived；File 经 save_index 写 session.json）后一次性原子发布；
    半成品不得被 list/scan/runtime 看见（SQLite/File 扫描均跳过 `.` 开头目录，
    可用隐藏 staging id/目录构建后原子发布）；平台不新增静默降级/产品私有
    fallback；
  - SessionService.clone_session_storage 为公开代理（原样返回结果；后端缺方法
    fail-visible SessionIndexUnsupported）；
  - SessionStore.finalize_cloned_session(staging_id, target_id) -> None 为公开
    staging → 最终 sid 原子发布接口：staging 必须已是补齐状态的会话目录
    （SQLite staging DB 必须已有 target_id 的 session_meta 行；发布前校验
    schema/foreign_key_check 并派生 `session.meta.json`；File 发布前把 staging
    `session.json.meta.session_id` 改写为 target_id）；target 不得已存在/
    已预留（reserve_sid 认领后可 finalize 落位）；非法/相同 id -> ValueError；
    缺失 staging -> FileNotFoundError；target 已存在 -> FileExistsError；
    校验失败 fail-visible（SessionCloneError）；rename 失败不覆盖目标且保留
    staging 供调用方清理/重试；成功后 staging 消失、预留标记释放；
    SessionService.finalize_cloned_session 为公开代理（缺方法 fail-visible
    SessionIndexUnsupported）；调用方先写完全部状态行再 finalize，最终 sid
    半成品不得被 list/scan/runtime 看见；
  - `fork_session_state(..., metadata_session_id=None)` 复制 attachments/uploads
    时统一 rebase `.input-attachment.json` 的 `session_id`/`relative_path` 到
    目标会话（logical/physical 同一路径；staging 目录用 metadata_session_id
    指向最终 sid；排除 `.locks`/supervisor，以及附件锁
    `.input-attachment.lock` 与未完成 `.part-*` 临时文件）；
  - 下游 WebUI 不做兼容。

**物理 fork 硬化（PLAN-000449 Phase 5——2026-12-16）**

```text
head/event 生产路径均走 SessionStore 物理克隆原语 + hidden staging +
finalize 原子发布；不存在 logical 全量重建 fallback。
source flush 后取快照：head 克隆必须匹配 plan 快照 max_seq（并发 append
⇒ BranchPlanStale fail-visible，不静默纳入未来事件）；task refs 查询限定
快照边界；event 前缀 SQL/File 只保留 seq <= boundary，未来 append 不可见。
失败注入（目标冲突/entries/DB rewrite/FK/meta/child/context）清理 staging
与全部新产品；目标冲突不得删除既有会话；源会话/源 lease/.locks 不变；
目标继续写从 prefix 边界+1 开始，不带源未来 seq。
性能边界（96e 临时副本，open 另计）：head ≤5s（整库字节级 copy/backup）、
event ≤8s（前缀克隆 + 窄扫描重建，无全量前缀事件重放）；2.4GB 合成库
实测记 REPORT-000765。
File 合同异常：损坏 events ⇒ EventLogCorrupt；源索引坏格式/非对象/缺
字段 ⇒ SessionIndexUnsupported；staging 索引类型/格式/meta 缺字段 ⇒
SessionCloneError；所有失败零半成品可见。
```
```

**0.50.10 迁移工具（Phase 3——`product/migrations/session_storage.py`）**

```text
稳定公共面（D1=A——PROP-000115 / PLAN-000468 R1/R2）：
  迁移管理面 deeparche.product.migrations（产品层；稳定模块面）
  控制台入口 deeparche-migrate-sessions（产品 wheel 唯一迁移 console entry）
  模块入口 python -m deeparche.product.migrations.session_storage
  静态清单 deeparche.product.migrations.registry（MIGRATIONS / MigrationSpec /
    get_migration；只登记元数据，不 import 实现、不执行、不自动迁移）
  报告格式 session-storage-migration/v2（MIGRATION_FORMAT / MIGRATION_VERSION；
    机器可读迁移报告，不是会话 schema）
  旧模块路径 deeparche.product.orch.session_migration 已删除，不保留 alias
入口（仅产品 wheel 提供）：
  deeparche-migrate-sessions（随产品 wheel 的控制台入口；--workspace 由产品模块
    直接解析为 <workspace>/.deeparche/sessions，并自动处理
    <workspace>/.deeparche/uploads；--sessions-dir 为高级入口）
  python -m deeparche.product.migrations.session_storage（同上；完整核心 + CLI）
路径规则：
  --output-dir PATH（隔离输出 sessions 根目录，帮助只展示此主名）；
  允许源外任意路径及同父目录兄弟目录；
  output == source / output 位于 source 内 / source 位于 output 内：拒绝，
    错误列出 source/output resolved path 与合法 sibling 示例。
  --uploads-dir PATH：仅与 --sessions-dir 搭配；缺省明确报告 uploads
    未处理（不猜工作区布局）。
读取（仅本工具）：events.jsonl / events.jsonl.N / events.jsonl.index /
                  session.json / checkpoint / fork / attachments/ /
                  <sid>.state/ / workspace uploads/<sid>/
写出（新格式）：  session.meta.json（A cache）+ session.db（B/C/D 权威）+
                  attachments/ + <sid>/.state/ + attachments/uploads/

字段：
  旧 session.json 原值迁入（meta/system_prompt/system_spec/checkpoint/fork/cost_data）；
  新字段从旧 history 推导：identity（checkpoint）/ fork / created_at / last_active /
    system_prompt（缺值时取最后 epoch）/ cost_data（缺失或非 schema=2 时从 turn 事件重建）；
  events-only：session_id 取目录名，name=""、message_count=-1/estimate=true，
    system_prompt 仅能从 epoch 推导，其余显式 unknown（system_spec/checkpoint/identity/fork/name）；
  event_id/seq/ts/kind/payload/turn_id 原样保留；torn tail 丢弃计数、seq gap 保留报告；
  非法索引/未知文件目录/事件损坏 ⇒ 单会话 failed，不猜默认值、不替换目标。

侧状态映射：
  旧 <sessions>/<sid>.state/        -> <sessions>/<sid>/.state/
  旧 <workspace>/.deeparche/uploads/<sid>/
                                   -> <sessions>/<sid>/attachments/uploads/
  uploads 内 InputAttachment 元数据 relative_path 改写为当前产品布局
  （.deeparche/sessions/<sid>/attachments/uploads/...），work_dir 在已知
  工作区时同步；缺少元数据/载荷、schema 不支持、目标已存在 ⇒ conflict，
  不合并、不伪造。无法关联会话的 uploads/.state 仅报告，不迁移/不删除。
  sessions/.locks 与 supervisor 永不迁移/复制/删除。

安全语义：
  dry-run 零写盘（will_migrate/already_migrated/conflict/failed + assets）；
  逐会话 staging 写 session.db + meta 并校验 DB 事件逐条一致、meta cache 一致；
  原地：DB/meta 原子替换；.state/uploads 先复制到 staging 再整体 rename 到
    会话目录内（失败回滚已安装文件/目录）；旧事件/索引/session.json 默认移入
    <sessions>/.migration-backup/<run>/<sid>/（--keep-old），旧 .state/uploads
    同样移入该备份目录（state/、uploads/）；--delete-old 显式删除；
    中断残留（DB 已装、meta 缺失）重跑时按 DB 修复 meta，幂等 already_migrated；
  隔离输出：--output-dir 只读源，整目录 rename 安装（含 .state/uploads）；
  不双写 events.jsonl 与 session.db；不建 workspace index；不改 WebUI；不自动启动。
```

**会话 writer journal 生命周期与删除语义（R1–R3——2026-12-20）**

```text
主会话 writer EventJournal（内容真源）的唯一 owner = 会话 SessionScope：
  - 装配 bind_new_session_journal 分支在 ensure_session_journal 成功后
    scope.own("event_journal", journal, closer=j.close)；登记在
    approval_pending 之前 ⇒ scope.close 逆序收尾时审批终态仍可写，
    journal 最后关闭；
  - resume 重建 Context 后，_rebind_resume_approval 把 rebuild_core 已挂载
    的 journal 登记到同一 resume scope（与子路径同一 owner 名）；
  - pending 首轮由平台 ensure_session_journal 在装配 scope 之外挂载，
    ProductRuntime.close 的兜底 _close_writer_journal 负责 detach + close。
```

```text
ProductRuntime.close 收尾顺序（写租约仍有效时 flush）：
  subagents/MCP/process/hot-reload -> scope.close（writer journal closer）
  -> 兜底 detach + close 当前 context.event_journal
  -> display journal close -> session_mgr.close
  只读 display journal 与可写 writer journal 分开，不混为同一 owner；
  EventJournal.close 幂等（File/SQLite 均有 _closed 短路），重复 close 不失败。
```

```text
会话切换 / 工作区重载：
  /sessions resume：SessionRuntime._restore 在 rebuild_core 成功后关闭旧
    context journal（旧/新不同），ProductRuntime 随后释放旧 writable 租约；
  /cd、/workspace use、reload_workspace：装配提交点关闭旧装配 writer
    journal；装配失败回滚不关闭旧 journal（事务语义不变）。
```

```text
SessionStore.delete 失败语义（SqliteSessionStore——产品默认）：
  bool 契约不变（是否删除至少一个产物）；失败不静默：
    busy（Windows WinError 32/5、EACCES/EPERM/EBUSY）⇒ RuntimeWarning
      含 session id + 理由；目录保留，返回 False；
    missing（目标本来就不存在，含重复 delete）⇒ RuntimeWarning 含 missing，
      返回 False；
    io-error（其他 OSError / 旁路产物仍存在）⇒ RuntimeWarning，返回 False。
  HarnessService.session.delete：会话仍被 host 打开 ⇒ session_busy；
  存储返回 False ⇒ HarnessError("session_delete_failed")，不谎报成功。
Windows：打开会话的 session.db 由 writer journal 的 SQLite 连接持有；
  必须先 ProductRuntime.close / session.close 释放连接再 delete（否则
  WinError 32 busy）。删除失败可重试，但根因修复是 journal 生命周期，
  不是 UI 重试；WebUI _close_state / UI 重试只是下游加固，不属于本契约。
```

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
  `IgnoreRules.is_ignored`（gitignore 语义）——`grep`/`glob`/`file_list`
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
  `fork_sidecars`/`fork_session_state`（fork 复制 attachments/uploads + sidecars；
  附件元数据 `.input-attachment.json` 统一 rebase session_id/relative_path）⇒
  `/sessions fork`、`/sessions copy`、`/sessions delete` 三处**零改动**
  （接入指南 `docs/extending.md` §1.2）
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
- 第一方 CLI import 规则（E6 最终守卫，OUT-000645）：
  `tests/test_api_contract.py` 把 CLI 模块分为 business/display/process_auth/
  entry 四类；business 的产品依赖只允许 `deeparche.product.harness`
  （业务 CLI→orch=0）；display/process/auth 的 orch/process 例外按
  “文件 + 模块 + 符号”精确登记（`CLI_DISPLAY_ORCH_EXCEPTIONS` /
  `CLI_PROCESS_AUTH_EXCEPTIONS`）；`--channel` 的 process/channels 入口
  只允许 `cli/main.py`（`CLI_CHANNEL_EXCEPTIONS`）。未登记 import 即失败；
  旧 78/79 条迁移基线已清零。第三方绕过 API 不阻止，但不保证稳定。

### 服务面细则（ProductRuntime——2026-09-21 批1 收束；**全部以实现为准**）

`tests/test_api_contract.py` 逐行校验本小节可引用块与符号（**文档↔代码一致守卫**）。

```python
from deeparche.product.api import (
    ProductRuntime, CommandContext, command_context_from, register_commands,
)
from deeparche.orch.service import (
    DisplayEvent, TYPE_REASONING, TYPE_REASONING_END, TYPE_TEXT, TYPE_TOOL_CALL,
    TYPE_TOOL_RESULT, TYPE_CONFIRM_REQUEST, TYPE_COMPACTION, TYPE_DONE,
    TYPE_ERROR, TYPE_WARN, TYPE_STEP_READY,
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
Snapshot.transcript = tail（PageResult[InteractionUnit, InteractionPageMeta]；
  limit = unit 数，默认 20，范围 1..100；没有 max_bytes/8 MiB 页选择）
Snapshot.view_epoch = 交互页 meta.view_epoch 同源（视图读取标识）；
Snapshot.latest_seq = 当前事件日志最新 seq（event.since 坐标）；
  snapshot.cursor 是选中完整 unit 的 end_seq，二者可不同、不得互相替代
Snapshot.state.tool_timings = 尾页工具执行耗时（sys_tool_timing 派生；
  call_id/tool_name/duration_ms/read_only）
TranscriptWindow.page_base = 只按 PAGE_BASE_KINDS 控制事件与目标
  event_id 批量 seq 索引查询构建（DisplayProjector.extend_page_base 单源；
  SQLite 走 idx_events_kind_seq / event_id UNIQUE；File 后端同语义内部回退）；
  snapshot/history 首查不得全量 iter_events
event.targets = 可见 user turn target 索引分页（rows/has_more/next_before_seq；
  limit 默认 EVENT_TARGETS_DEFAULT_LIMIT=100 / 上限 EVENT_TARGETS_MAX_LIMIT=500，
  必须正整数；limit<=0/超大/非法 before_seq fail-visible；
  可见性 = TimelineVisibility/TimelineIndex seq 坐标单源（reset/revert/branch）；
  控制事件 + 候选 user turn 按 D 类派生目标索引
  idx_events_user_target_seq（events 唯一真源；可写入打开/rebuild_index
  重建）分批向前读取，首查不得调用 _full_events/_full_events_for_targets
  或全量 iter_events；File 后端同语义内部流式回退）
history_page.tool_timings = 同页工具执行耗时（与 records 同页事件范围）
完整可见历史 = Snapshot + history_page/export
FileSessionStore.load_window().transcript = orch 内部中性窗口/分支可见投影，
  不是公共完整 transcript；不读取 display 配置；不新增 full/第二读取
展示记录完整投影（OUT-000719 的 16KiB 截断契约已退役）：
  当前行为：
    语义字段（text/tool_result/tool_arguments/compaction.summary/
      control text）完整返回，不附加 truncated/truncated_fields；
    没有 DISPLAY_FIELD_MAX_BYTES/DISPLAY_PAGE_MAX_BYTES 遗留阈值；
    作用面 = event.snapshot.state["transcript"]、event.history.items
      （InteractionUnit.records）、session.show items；同 display_record；
    大 media_base64 不内联，part 上返回 media_ref
      （retrieval="event.detail"）；http(s) media_url 原样保留；
    原始 EventLog/session.db 事件内容/数量/字节不变；event.since/stream
      保持完整原始 payload（不裁剪）。
event.detail(handle, *, event_id) / ProductRuntime.event_detail(
  attachment_id, event_id) -> EventEnvelope：经 journal.get_event 端口单源
  读取单个完整原始事件（不裁剪；不重放全历史；只读不写盘/不改 runtime）；
  不存在/非法（空/空白/非字符串）event_id -> HarnessError
  ("event_not_found") fail-visible
```

**输入历史（workspace-scoped，2026-12-06）**：

```text
input_history(*, limit=None) / record_input_history(text) / clear_input_history()
存储 = <work_dir>/.deeparche/input_history（JSONL，UTF-8）
上限 = [display].input_history_max（默认 200）/
       [display].input_history_max_bytes（默认 1048576）
硬上限：非无界集合（最多 200 条 / 1MB；超限丢弃最早记录）；保持 limit
取最近 N 条，不引入第二存储，不做 cursor 分页。
不进入 EventLog/session/模型上下文；API 不暴露文件路径。
CLI 经同一 API 适配 InMemoryHistory；旧包目录 .deeparche_history
不读取、不迁移、不双读/fallback。
```

**构造**（构造即装配——配置/凭证/沙箱/工具/会话）：

```python
ProductRuntime(*, provider=None, model=None, api_key=None, work_dir=None,
               session_id=None, hooks=None, register_tools=None,
               on_approval=None, sandbox_mode=None, session_overrides=None,
               llm=None, load_env=True, restore_product_state=False,
               agent=None, extra_dirs=None)
```

`llm=` = 注入 LLM 替身（测试/自定义协议）；`load_env=False` 关闭来源层 .env 加载。
`agent=` = 初始智能体预设名（None = 装配默认；未知预设 ValueError）；
`extra_dirs=` = 产品工具源额外目录（传给装配；不是完整装配工厂）。

**回合**：

| 方法 | 语义 |
|------|------|
| `run(task, *, on_approval=None, on_event=None, emit=None) -> TurnResult` | 同步完整回合（`final_content`/usage）；同时刷新 `last_content` |
| `stream(task, *, on_approval=None) -> Iterator[DisplayEvent]` | 流式回合（后台线程驱动；消费完即 finalize——消息入库/快照/会话保存） |

**事件**（`DisplayEvent.type`；常量 `TYPE_*` 定义于 `deeparche.orch.service.events`，
展示层唯一事件契约，内容一律不可信）：`reasoning` / `reasoning_end` / `text` /
`tool_call` / `tool_result` / `tool_result_rewrite` / `confirm_request` / `compaction` /
`done` / `error` / `warn`。

**审批回调 `on_approval`**：`(info: ApprovalInfo) -> "approve" | "deny" |
"remember"`；`None` = 拒绝（安全默认）；`run`/`stream` 可逐次覆盖构造期默认。
`ApprovalInfo`（`product.api.display`，`harness` 重导出）字段：`request_id` /
`session_id` / `call_id` / `args_hash` / `source`（身份，来自确认事件/loop
ticket）与 `tool_name` / `args_display` / `risk_line` / `model_reason` /
`system_reason` / `status`（展示；实时确认 `status="requested"`）。展示字段
不是身份来源——不做展示字符串反查；本地/总线审批面板文案不变。

**审批事实（M1.2）**：`sys_approval` 请求/决策事件（`session_id/request_id/
call_id/tool_name/args_hash/status`；模型不可见）是审计事实源；决策在
`tool_dispatch` barrier 前 durable。审批总线 `ApprovalRequest/Decision` 与
`audit.log` 均带 `session_id/request_id`，`list_pending(session_id=)` 隔离；
`sys_internal` 永久排除 approval。工具 side-effect/process 另有
`sys_tool_start/sys_tool_end`（outcome applied/not_applied/unknown），
`tool_effect` barrier 前置。
`sys_tool_timing` = 所有**实际执行**工具的唯一 canonical 执行耗时
（`call_id/tool_name/duration_ms/read_only`；非 critical，先于 critical
tool_result 写入并借用其 fsync）：`duration_ms` 只含 handler/process host
执行边界，不含审批等待/线程排队/模型生成；未实际执行不写（展示端为
null）。`sys_tool_end` 只承担 side-effect/process 生命周期，不携带
`duration_ms`。

**会话时间线分支 API（2026-12-06）**：

| 方法 | 语义 |
|------|------|
| `fork_session(attachment_id, *, event_id=None) -> ForkResult` | 头/事件前缀 fork；`event_id` 必须是可见 user turn start（目标 user event 不进入新分支）；成功后旧 attachment 失效，返回新 controller attachment |
| `revert_plan(attachment_id, *, event_id=None, turn=None, checkpoint=None, scope: str) -> RevertPlan` | 只读计划；`event_id` 必须是可见 user turn start；计划报告 `target_event_id`（实际 cut boundary）与 `target_user_event_id`（selected user turn），plan_id 绑定当前 view/head |
| `revert_commit(attachment_id, plan_id) -> RevertResult` | 提交计划；视图/头变化 → `StaleGeneration`（stale_view_epoch） |
| `revert_undo(attachment_id, steps=1) -> UndoResult` | 撤销已有回退；空栈 `performed=False` |
| `branch_info(attachment_id) -> BranchInfo` | 只读分支来源/成本策略/回退栈/视图头；并报告最近 `sys_branch` 的 `target_user_event_id`（旧 branch 为 None） |

API 与命令共用 `SessionBranchService`；event target 错误稳定 code =
`target_not_found` / `target_not_visible` / `target_not_user_turn`
（assistant/tool/control 不静默映射）；`target_not_safe` 不再作为 event
target 错误。checkpoint 是独立保存点，不参与 user-only target 改造。
pending 空会话 → `SessionNotOpen`。

**命令桥**：`execute_command(text, *, ctx=None, **ctx_kwargs) -> bool`（经注册表
`find_command` 分发；命中返回 True）。命令集 = 运行时注册表：

- **业务命令**（`register_commands`——**29 条**）：`/agent`
  `/approval` `/auth` `/cancel` `/cd` `/checkpoint`
  `/checkpoints` `/cleanup` `/compact` `/config` `/cost` `/cost-display` `/decide` `/diff`
  `/help` `/max-turns` `/model` `/name` `/new` `/pending`
  `/provider` `/pwd` `/reload` `/sandbox` `/save`
  `/sessions`（`list|resume|show|rename|copy|delete|fork|revert`，唯一会话命名空间）
  `/thinking` `/verbose` `/workspace`
  （**清单以 `register_commands` 实测为准**——2026-12-01 校准；
  2026-12-02 P4：`/reload` 收编为全局 always-on 命令，不随
  `product:hot_reload` pack/policy 消失）；
  S4 移除独立 `/resume` 命令（由 `/sessions resume` 取代）；
  2026-12-06 PLAN-000399：会话分支统一为
  `/sessions fork`、`/sessions revert`（无 alias/旧位置参数/双语法）。
- **命令确认（`[approval].command_confirmation`）**：破坏性命令 handler 的确认
  一律经 `CommandContext.confirm`（唯一门禁）；`permissions.toml`
  `[approval].command_confirmation`（缺省 `true`）为 `false` 时 `confirm`
  直接返回 `True`（不调用展示实现、不发布审批总线、不等待）——TTY / 非 TTY /
  `--exec` / `--task` / 服务面 / 渠道一致。`true` 时由展示实现决定怎么问；
  渠道只提供展示，不读取该配置。该开关与工具权限审批
  （`[approval].tool_confirmation`）正交。
- **命令错误与默认值（D 系列）**：`/config restore` 备份不存在/非法、
  `/sessions revert` 0 轮/目标不存在、`/sessions revert undo` 非数字/负数/0
  均为 `user_error`（exit 2），不中止 `--exec` batch；
  `/sessions revert undo` 无参默认 1；
  `/workspace add` 无参默认 `ctx.work_dir`（缺失才回退 cwd）；persistent
  条目 id 跨 `/sessions resume` 稳定（checkpoint 保存 id；缺失/损坏才重生成）。
- **能力命令**（随对应工具族注册，默认 10 条）：`/tools`（通用工具）、`/notices`、
  `/code_index`、`/todo`、`/skills`、`/persistent`、`/mcp`、`/subagent-cancel`、
  `/goal`（**会话级**目标——2026-10-13 校准：状态随会话保存，`/sessions resume` 恢复 ·
  `/sessions fork` 复制 · `/new` 无目标；旧工作区级落点已废弃）、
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
token_start, token_end, raw_prefix}`，不写盘。候选行形状为
`{value, label, detail}`；`active` 是**可选语义字段**：只有当前生效的候选
携带 `"active": true`（P0/P1 状态类命令：`/approval mode|presenter`、
`/provider`、`/model`、`/agent`、`/thinking`、`/sandbox mode`、`/verbose`、
`/cost-display` 的实际生效值；P2：`/workspace use` 的当前工作区），未命中/
无 active 数据时省略该键（不输出 `active: false`），`value/label/detail` 与
候选顺序不变；`active` 只用于展示标记，不是状态源。

`active` 由**命令持有者**提供：`CommandDef.extensions`（core 只保存
opaque 扩展数据——不读取/不解释/不执行，不进入模型/事件/序列化/授权）中的
固定产品命名空间 `"deeparche.product.completion"` → `{"active": provider}`；
resolver 只读**当前命令 spec** 的该命名空间，调用
`provider(context, command, source, text)`（`context` 为只读
`CompletionContext`，无上下文/无 provider/异常 ⇒ 不标记），并按候选值过滤。
runtime 不维护 command/source 名单；新工具在自己的 `CommandDef.extensions`
注册 provider 即可生效，无需修改 runtime。CLI 本地命令（`/display`）同契
约，扩展随 `LOCAL_SPECS` 持有；`active` 只进展示 meta（`"* " + detail`；
detail 空为 `"*"`），不进入 value/label/display/插入文本。
`token_start/token_end` 在**完整 raw**（命令首行）上按 `core.command_grammar.tokenize`
计算，覆盖完整 raw token（引号/反斜杠字面/空格/未闭合引号；cursor 在 token 内、
中间或末尾一致）；`prefix`/`raw_prefix` 与过滤/视图只看 cursor 前文本。
CLI/调用方直接消费 API span，不再 import core tokenizer 自行补算。

**Tier2 命令宿主面**：`dispatch_command(ctx, spec, text, *, after_sync=None) -> bool`
——调用方已通过 registry 命中 `spec`；只填 ctx、调用 `run_command`、可选执行
`after_sync`；不查 registry、不捕获展示异常；`after_sync` 异常传播给宿主。
`ProductRuntime.execute_command` 仍是 Tier1 嵌入方的直连命令入口；CLI/
ChannelHost 的日常命令必须经 `deeparche.product.harness` `CommandService`（2026-12-07
T7 收口：无私有命令旁路，不建第二 parser/registry）。

**会话与恢复**：`session_id`（当前会话 id）；`resume(session_id)` 单源恢复
（`SessionRuntime.open`——与 CLI `/sessions resume` 同源）；构造 `session_id=` +
`restore_product_state=True` = 续接并应用产品语义（LLM 设置/预设身份视图/倾向重放；
单源 `product/orch/restore`）。会话首次落盘时 checkpoint 记录 active 配置快照
（`provider`/`model`/`agent`；`thinking_effort` 仅 `/thinking` 显式写）；resume 按
该快照恢复并同步 active/startup/capabilities/cost pricing（`PLAN-000418`）。
快照存在但 provider/key/model 不可用 ⇒ `restored=false` + 可见 `fallback_reason`
（不静默冒充成功）；旧会话无快照 ⇒ 保持既有 fallback，不伪造。`sessions` 列会话；
会话数据落 `SESSIONS_DIR`（第三方互操作契约）。

**工作区切换（运行期事务化重装配）**：`reload_workspace(target) -> dict`——
序列单源 `product/orch/reload.py`（归一化/信任门禁/幂等）；`ProductRuntime`
在 `_assemble_workspace` 内做运行时事务（失败不改 `work_dir/session/loop/
context/tools/commands/on_approval`，旧 hot_reload 只在提交时停止）。结果：

| 键 | 语义 |
|----|------|
| `ok` / `work_dir` / `noop` | 门禁与幂等结果 |
| `rebuilt` | 本次**实际重建**的生命周期项：`workspace` / `session` / `commands` / `channel_tools` / `tool_view` / `hot_reload` |
| `not_rebuilt` | 未重建项与原因：`[{item, reason}]`（不猜） |
| `preserved` | 保留的活绑定：`on_approval` 为 `live`（Display/宿主注入，重装配不重置） |
| `queue` | 面填充：`cleared`（新会话）/ `preserved`（noop/失败） |
| `session_id` | 新会话 id（切工作区 = 新会话） |

**配置来源（只读）**：`config_source() -> {"layer", "directory", "label"}`：
`layer` 为 `local|user|none`；`directory` 为当前来源目录或 `None`；`label` 为
本地级/用户级/内置默认。只读、不写盘、不返回 secret、不暴露 orch `ConfigSource`
对象；调用方据此展示/路由，不据此改变来源优先级。

**安装期/产品公共配置目录契约**：`deeparche.product`（同源重导出：
`deeparche.product.channels`、`deeparche.product.process.config_env`）导出
`ConfigDirInfo(layer, directory, label)` / `resolve_config_dir(work_dir=".", *,
config_dir=None, include_user=True)` / `channel_config_dir(channel_name, *,
work_dir=".", include_user=True, create=False)`：
默认路径复用 `orch.config.resolve_config_source` 单源（`local|user|none` 三态，
不写盘、不返回 secret/内部 `ConfigSource` 对象、不改变来源优先级）；显式
`config_dir` 必须存在且为目录（相对路径基于 `work_dir`、`~` 展开），缺失/非法
（空串、NUL、文件等）`ValueError` fail-visible，且不写入、不改变运行时来源优先级
（`layer="explicit"`/`label="显式目录"` 仅作路径投影）；`channel_config_dir`
与渠道激活 `ChannelContext.config_dir` 同源。安装期 helper 不进入
`product.harness` 运行时。

**配置读写（非交互）**：

| 方法 | 语义 |
|------|------|
| `config_get(key, *, target="deeparche")` | 返回 `{target,key,value}`；默认返回原始值 |
| `config_list(section="", *, target="deeparche")` | 返回 `{target,section,keys}`；不返回值 |
| `config_set(key, value, *, target="deeparche")` | 返回 `{target,key,verified,backup,value}`；value 为原始输入值 |
| `config_unset(key, *, target="deeparche")` | 返回 `{target,key,removed,backup}` |
| `config_backups(*, target="deeparche", limit=50, cursor=None)` | 返回分页 `{items: [{name,mtime,size}], next_cursor, has_more}`；不含绝对路径 |
| `config_restore(name, *, target="deeparche")` | 只接受备份文件名；返回 `{target,name,verified,pre_backup}`；不返回备份内容 |

`target` **只允许** `deeparche|permissions`（绝对路径/其它值 → ValueError）；
`config_set/unset` 委托 `ConfigManager`，不复制写/备份逻辑；
`config_backups` 为游标分页读取：稳定 keyset `(mtime, name)` 倒序（备份名唯一
tie-break）、`limit` 默认 50 / 上限 500（`CONFIG_BACKUPS_DEFAULT_LIMIT/MAX_LIMIT`）、
`limit<=0`/超大/非法类型与非法/跨目录 cursor 均 fail-visible；只限制读取，不做
retention，不改变备份文件格式/生成路径；`config_restore` **仅 name-only 暴露**，
不接受路径，restore 语义不变。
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
`cost_full(context_window=None)`（presenter 输出，读取同一账本）；
`cost_report(*, include_turn_rows=False, verify=False) -> CostReportInfo`
（默认读取已维护派生成本账本/摘要，不重放全量事件；`include_turn_rows=True`
有界返回最近 turn rows（超过上限时 `turn_rows_has_more` +
`turn_rows_next_before_turn_id`）；`verify=True` 显式重放完整事件并以事件
为真源，非一致写 `cost_data_mismatch` diagnostics）；`cost_turns(limit=50,
before_turn_id=None, owner="main") -> CostTurnsPage`（派生账本轮次游标分页）；
`cost_steps(limit=50, turn_id=None, before_step_id=None, owner="main",
event_id=None, step_id=None) -> CostStepsPage`（**step 成本真源投影**：
`event_id`/`step_id` 只读当前 Context 热窗口单事件；历史/分页走事件页增量
读取、不构造全量事件列表；返回 completed/partial/cancelled step；
不写盘、不重算历史、不按当前价重估）；`close()`（保存会话）。

公开冻结 DTO（`product/harness` 导出，`product/api/display.py` 单源）：
`UsageInfo` / `TurnCostInfo` / `CostReportInfo` / `CostTurnsPage` /
`CostStepsPage`（嵌套 `PricingInfo` / `MoneyInfo` / `CostComponentInfo`），
全部 `to_dict()` JSON 可序列化，不携带内部 `CostTracker` /
`SessionCostReport` / `CostEntry` / `Usage` 对象。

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

**队列编辑（WUI4/WUI6）**：`queue_page`/`queue_update`/`queue_remove`/
`queue_clear` 仅作用于 **pending 业务项**；`in_flight` 不可改/删/清空；
observer attachment 写拒绝（`PermissionDenied`）；空文本拒绝。清空保留
in_flight，FIFO/控制消息语义不变。`queue_page(attachment_id, *, limit=50,
cursor=None)` 返回有界页 `{items, next_cursor, has_more, depth}`（默认 50、
上限 500；稳定 keyset `(seq, item_id)`；`depth` 为精确 pending 总数；
`limit<=0`/非法 cursor fail-visible；O(limit) 投影不复制队列）。

**队列所有权 = 当前会话（PLAN-000417）**：`InputQueue` 属于会话，`ProductRuntime`
只是当前 session 的 host。成功切换会话（`/new`、`/sessions resume|fork`、`/cd`、
`/workspace use`、`session.fork`）后：旧队列 `close` —— 旧 pending 丢弃、**不迁移**；
`in_flight` 条目已出队并归执行层，**不取消**，由当前命令/回合独立完成；新会话得到
新的空队列；旧 handle 失效，`new_handle` 返回。失败/用户取消（session_ref 未变）⇒
旧会话与旧队列原样保持。`reload_workspace` 的 `result["queue"]` 契约保留：
成功非 noop → `"cleared"`；noop/失败 → `"preserved"`。不建第二 InputQueue，
渠道不自建队列。

**原子认领（R4）**：`InputQueue.claim_head(item_id)` 在同一 `_lock` 内验证
「pending 队首 == item_id 且无 in_flight」并置 in_flight（唯一的指定条目
消费入口）；`process_claimed(claim)` 在锁外执行既有 handler，finally 清
in_flight/写 completed/审计；`process_item(item_id)` = 两者组合；
非队首/不存在/在途/消费者忙 → 结构化 `not_ready`，**不消费其他条目**。
`turn.stream`/`turn.run` 仍走 `process_until`（行为不变）。

**Harness 公共队列/驱动面（PLAN-000416）**：渠道只经稳定 DTO/操作使用
InputQueue（不导出 InputQueue/ProductRuntime/process_until）：

| 方法 | 语义 |
|------|------|
| `queue.create(handle, kind, payload, *, source="api", attachments=None, attachment_media=None)` | 入队业务项（仅 `user_text` / `command`；`confirm`/`cancel` → `queue_kind_forbidden`）；返回 `QueueAccepted`；`user_text` 与 `turn.submit` **共用同一用户文本入队原语**（附件准备/payload/槽/enqueue/失败回滚）；`command` 不接受附件 |
| `queue.get(handle, item_id)` | **canonical typed read**：返回 `QueueItemInfo`（pending/in_flight 同一形状，含 `enqueued_at`/`ts` 与 payload 单源的 `attachments`/`media_parts` 摘要；`in_flight=True` 只读）；不存在 → None |
| `queue.list_items(handle, *, limit=50, cursor=None)` | **canonical typed 游标页**：返回 `PageResult[QueueItemInfo, QueuePageMeta]`（`items` + typed `page.next_cursor/page.has_more/page.depth`；与 `queue.get` 同一 DTO 形状；不含 in_flight——用 `get` 读取在途条目；`limit` 1..500 正整数，非法 cursor/limit fail-visible） |
| `queue.list(handle, *, limit=50, cursor=None)` | 与 `queue.list_items` **同形同源**（`PageResult` + `QueuePageMeta`；不再有 legacy dict 行/无界返回）；稳定 keyset 入队序 `(seq, item_id)`；`depth` 精确 pending 总数 |
| `turn.status(handle, *, limit=50, cursor=None)` | `TurnStatus`：`pending` 为有界首页 `tuple[QueueItemInfo]`，`pending_next_cursor`/`pending_has_more` 支持继续翻页；`depth` 精确 pending 总数；`in_flight`/`driver` 保持；不隐式返回全部 pending |
| `queue.update/remove/clear` | 现有 pending 语义不变（in_flight 拒绝；observer 写拒绝）；`remove/clear` 同步清理对应 drive 回调槽 |
| `turn.stream(...).accepted` | `TurnAccepted` 在返回流对象前可见；迭代事件不变；条目不注册可二次 drive 槽（一次性直连回调） |
| `turn.drive(handle, item_id, ..., confirm=None, select=None, render_history=None)` | 只驱动 FIFO 队首（原子认领；否则 `queue_not_ready`）；user_text → `DisplayEvent`，command → `QueueItemResult`（含 `cancelled`/`status`）；命令上下文与 `command.execute` 同源注入回调；不 enqueue；`accepted.ts` 取目标条目真实受理 ts |
| `turn.run(..., on_event=...)` | 透传既有 DisplayEvent 回调；timeout/error/cancelled 不变 |

`turn.stream` / `turn.drive` / `turn.run` 是同一会话的三个 driver 入口：
进程内单 driver lease（`turn.status().driver` 只读投影），第二个 driver →
`HarnessError("turn_busy")`；`close()` 只取消自身回合。InputQueue 仍是唯一
业务队列（FIFO/max_depth/source/审计不变），渠道不自建第二队列。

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
| 装配入口 | `ChannelLauncher(harness, registry).activate(descriptor\|name, config, approval_presenter, can_decide, session=handle)`：只解析声明、import entry 工厂、构造 Display 并 start/stop；`ChannelContext` 只携带 `harness`（`HarnessService` 公共面）、`session`（`SessionHandle`）与声明字段，不直接持有 `ProductRuntime`。非 CLI 宿主的生命周期单源在 `product/process/launch_host.py::launch_host(options, registry=...)`：process 创建 HarnessService + 初始句柄；终端 Ctrl+C / UI shutdown / 错误只 `request_stop`，由 host 主线程执行 `launcher.stop(display)`、卸载渠道工具、有界 `session.close`；Windows console processed 模式由 daemon guard 维护 |
| 边界 | 只登记声明与装配入口——不写回合逻辑、不复制队列/审批；出站通知（feishu_send 等）是 **tool.toml** 工具，不是渠道；飞书入站渠道已归档（归档目录不维护） |
| 渠道作用域工具 | `channel.toml [channel].tools`（相对 channel.toml 的 pack 根）→ **`product.process`** 的 `ChannelRuntimeHost` 在 runtime 构造完成后调用 `install_channel_tools`（默认使用该 runtime 已加载的根 `[tools]`；复用 `product/tools` 的统一 pack 链：discover/manifest/registrar/RegistrationPlan，`ToolDef.scope="channel:<name>"`，进入独立 channel registry 并并入当前 `loop.tools` 视图）；`/agent`、`/sessions resume`、`/cd` 重建视图后重新并入；停止时先 `uninstall_channel_tools` 再关闭 runtime。工具解析/安装失败或 Display 启动失败 ⇒ process 回滚卸载并关闭半成品 runtime（fail-visible） |
| 渠道工具 API | `install_channel_tools(channel_name, tool_root, tools_config=None) -> list[str]` / `uninstall_channel_tools(channel_name) -> None` 是 runtime 低层能力，只由 `product.process` 渠道装配调用；`ChannelLauncher`/`ChannelContext`/Display 不接触。`tools_config=None` = 使用本 runtime 已加载的根 `[tools]`（scoped：只把该 pack 的 `[tools.<pack>]` + `config_requires` 交给它）；显式 `{}` = 空配置；显式 dict = 最终配置（完全接管，不合并根 `[tools]`）。渠道实例/display 配置仍归 `ChannelContext.config`，不在 `[tools]`。引用计数属于**同一 ProductRuntime**——同 runtime 重复 install 只增计数，归零才清理 |

渠道工具归属（DEC-000126 D4 / DEC-000127 N2 / E5）：`channel.toml [channel].tools`
的解析、install/uninstall、激活与回滚归 **`product.process`**；process 经
`ChannelRuntimeHost`（runtime_factory）在 runtime 构造完成后安装、停止前卸载，
`product.harness` 只消费已初始化 runtime，不提供 channel tools 构造绑定或
`install_channel_tools` / `uninstall_channel_tools` 业务方法。`ChannelRuntimeHost`
按 `session.open/resume` 传入的 `restore` 构造 runtime（open=False、
resume=True、pending=False），只转发意图，不复制产品恢复逻辑。

渠道层运行时仍共用同一 `InputQueue` / 审批 / EventLog（`source` 是入队标签）；
渠道不建立第二套 session/queue/approval/event/tool 业务真相。

## 产品·harness（唯一渠道公共 PyAPI——2026-12-07 T4）

`deeparche.product.harness` 是渠道/CLI 与 harness 内部之间的**唯一公共入口**：

```python
from deeparche.product.harness import HarnessService, SessionRef
```

- `HarnessService(work_dir, *, runtime_factory=None, host=None,
  attachment_media="path")` 组合产品领域服务：
  `workspace`/`session` 结构操作走 T1/T2；`session.open/resume/close/create` 走
  T3 `HarnessHost` + 既有 `ProductRuntime` 生命周期；`turn`/`event`/`attachment`/
  `approval`/`queue`/`command`/`config`/`agents`/`cost`/`input_history` 全部委托现有
  `ProductRuntime` 单源（不复制 turn/queue/approval/event 业务）。
  注入的 `runtime_factory` 签名为 `factory(ref, *, restore: bool)`：
  `session.open` 传 False、`session.resume` 传 True、`session.create` 传
  False（0 兼容内部协议；注入方按意图构造/配置 runtime）。
  渠道工具（`channel.toml [channel].tools`）的解析/安装/卸载/回滚归
  `product.process`（E5 经 runtime_factory/宿主装配落地）；harness 只消费
  已初始化 runtime，不提供 channel tools 构造绑定或 install/uninstall 面。
  `attachment_media` 是渠道级附件媒体默认（`path`|`auto`；回合参数优先）。
- `workspace.use(ref, handle=...)` 复用 `product/orch/reload.py` 单源：不给句柄
  只切换 facade 默认工作区（下一次 `session.create` 使用）；给句柄则对该会话
  执行重装配 + 新会话，Host registry key/writer lease 迁到新 `SessionRef`，
  返回 `WorkspaceBinding`（含可用于后续 turn 的新句柄）。
- `session.create(workspace_ref=None)` 只建内存 pending 会话：session_id 由
  装配内部生成（不接受客户端 ID），首次 turn 才物化；pending close 不落盘。
- `session.resume(handle)` 应用 checkpoint 配置快照（provider/model/agent/
  显式 thinking_effort）；恢复后，由当前会话派生的系统模型调用
  （标题/摘要/审批）与子代理均使用恢复后的模型；不新增公共字段。
  `session.open(handle)` 保持**不恢复**产品配置
  （调用方显式配置）。渠道 runtime 与普通 session 同语义（不再有固定
  `restore_product_state=False` 的渠道例外）。`session.restore_info(handle)
  -> SessionRestoreInfo` 是只读查询：`source` = `checkpoint|fallback|none`、
  `restored`、`fallback_reason`、`restore_requested`、`restore_applied`、
  `restore_skipped_reason`（open/新会话 = `open_no_restore`、resume 无快照 =
  `no_checkpoint`、fallback = `fallback`、已应用 = 空）与 saved/active 对比
  （供渠道诊断，不改变会话状态）。
- `session.fork(handle, event_id=None)` 复用既有 `fork_session`（event 仅接受
  user turn start）；同一 runtime 切到新 session id/generation，Host 接收
  rekey，旧句柄由 generation 保护失效。
- `session.state(session_ref | SessionReadHandle)` -> `SessionState`：轻量最新状态
  （durable：`info` / `latest_seq` / `latest_compaction_seq` / `view_epoch` /
  `count_state` / `count_is_estimate` / `count_stale` / `last_event_at` /
  `updated_at`；`runtime` 仅读取 Host 已打开会话的 live 投影，不自动
  open/创建 runtime 或 lease；传入 durable `SessionReadHandle` 时恒为
  `runtime=None`；传入 live `SessionReadHandle(live=True/runtime_attached=True)`
  时 `runtime` 来自其 observer 所附着的同一 runtime）。
  `latest_seq` 与 `event.since` 同 seq 坐标；`snapshot.cursor` 是选中完整
  unit 的 end_seq（二者可不同，见《分页契约 v2》）；`view_epoch`
  复用展示 page_base 控制事件投影（与交互页 meta 一致）；`count_state` =
  `known`（可信）/`estimate`（估算且计数可用）/`unknown`（计数<0 或 stale 不可信）。
- `state.list/read/watch(session_ref)` -> `MetadataView[StateRecord]` /
  `StateRecord` / `StateWatch`：**只读**工具持久化的会话 `.state/`
  （`<sessions>/<sid>/.state/`）；
  与 `session.state`（会话运行态/索引投影）不是同一概念。`session_ref` 只接受
  `SessionReadHandle` 或经现有 session catalog 校验的 `SessionRef`（裸
  session_id/任意路径 => `invalid_argument`）；不打开 runtime/lease、不写盘、
  不写 EventLog/模型上下文、不自动推送 WebUI。`list` 只列 `.state/` 顶层
  可见普通 JSON 且只给元数据；`read` 返回完整 `data`；`watch` 首项为
  metadata-only `snapshot`，随后按 revision（文件字节 sha256）去重发
  `updated`/`deleted`，事件不含完整 data，客户端按 revision 自行 `read`。
  `watch` 由进程级共享 `StateWatchHub` 提供（每进程一个轮询线程；订阅 key
  是 canonical 会话 `.state/` 目录，`work_dir` 不是 key）。
  没有通用 write/delete（工具语义仍归工具自己）；缺 session =>
  `session_not_found`，缺 state => `state_not_found`，损坏/非信封 =>
  `state_corrupt`，错误不回传文件路径。
- `session.get(session_ref)` -> `SessionDetail`：仅 metadata/checkpoint
  （`session_ref` / `info` / `checkpoint`），不加载历史、不打开 runtime；
  传 `SessionReadHandle` 按能力矩阵 fail-visible `read_only_unsupported`。
- `session.show(session_ref | SessionReadHandle, *, limit=20,
  cursor=None, direction="backward")` ->
  `PageResult[InteractionUnit, InteractionPageMeta]`：会话只读交互页
  （durable 视图：不打开 runtime/lease；durable/live `SessionReadHandle`
  均走同一只读历史投影，live 句柄先校验其 observer attachment 仍有效），
  与 `event.history` 同形同源（items 为完整 unit；`records` 共用完整展示
  投影 `display_record`（语义字段不裁切；大 media_base64 以
  `media_ref`/event.detail 表示）；`limit` = InteractionUnit 数，
  默认 20、范围 1..100（不是内部事件扫描页）；`limit=0`/超限/非法
  cursor 均 fail-visible；不保留旧 turn_dicts/messages/page 形状。
- **只读会话视图（Layer A durable / Layer B live observer）**：
  `session.read(session_ref)` -> `SessionReadHandle`（字段仅
  `session_ref` / `mode="read_only"` / `live` / `runtime_attached`；无
  lease/owner/attachment，不是 writer `SessionHandle`；缺失/旧格式/损坏
  fail-visible `session_not_found` / `migration_required` / `session_corrupt`）。
  `session.read` 只接受 `SessionRef`（传入 `SessionReadHandle` 为
  `invalid_argument`）。`live=False` / `runtime_attached=False` 是 durable
  句柄的稳定字段；durable 的 `session.state(...).runtime` 恒为 `None`，
  runtime-only 读返回 `read_only_live_unavailable`（details 携带
  `method` / `live` / `runtime_attached`），不伪造 queue / `in_flight` /
  approvals / 空对象 / 空闲 runtime。

  **能力矩阵**：

  | 调用 | Layer A durable (`live=False`) | Layer B live observer (`live=True`) |
  |---|---|---|
  | `session.state/show`、`event.snapshot/history/since/detail` | 支持（只读 durable） | 支持（live runtime 单源） |
  | `session.restore_info/branch_info`、`turn.status`、`queue.get/list/list_items`、`approval.list/get`、`config.source/get/list/sections/keys/backups`、`cost.summary/full/report/turns/steps`、`input.storage`、`input_history.list`、`attachment.get`、`event.targets/stream`、`command.candidates`、`startup/capabilities` | `read_only_live_unavailable` | 支持（observer 只读） |
  | controller-only（`turn.user_activity/boundary`） | `read_only_live_unavailable` | `read_only` |
  | mutations（`turn.submit/stream/run/drive/cancel`、`queue.create/update/remove/clear`、`approval.decide`、`config.set/unset/restore`、`input.attach/drop/cleanup`、`input_history.record/clear`、`attachment.attach/detach/transfer_controller`、`command.execute`、`session.rename/copy/move/delete/open/resume/save/revert_*/fork`、`workspace.use(handle=...)` 等） | `read_only` | `read_only` |
  | `session.close(read_handle)` | `read_only` | 只 detach 自身 observer attachment（不影响 writer/runtime） |
  | `session.get(read_handle)` | `read_only_unsupported` | `read_only_unsupported` |
  | `attachment.list/storage/cleanup` | `unsupported_capability` | `unsupported_capability` |

  - **Layer A durable**（Host 未打开该 runtime ⇒ `live=False` /
    `runtime_attached=False`）：不自动 open/runtime、不加载工具/模型、不
    acquire writer lease、不刷新/写 `session.meta.json`/事件日志；仅支持
    `session.state(read_handle)`、`session.show(read_handle, ...)`、
    `event.snapshot/history/since/detail(read_handle)`；runtime-only 读按上表
    `read_only_live_unavailable`；mutation 统一 `read_only`；矩阵外方法
    fail-visible `read_only_unsupported`。`SessionReadHandle(live=True/
    runtime_attached=True)` 若并非 `session.read` 在该 Host 已打开 runtime
    上注册签发的句柄（含伪造句柄/已关闭 live 句柄），读取路径按
    `read_only_live_unavailable` fail-visible（不伪造 live）。
    只读参数与错误语义：`event.since/stream` 的 `limit` 严格 1..2000；
    `event.history` 与 `session.show` 的 cursor/limit 拒绝 bool/float/字符串/
    负数（`invalid_argument`）；`event.history`/`session.show` 的 `limit`
    是 InteractionUnit 数（默认 20，范围 1..100），不是内部事件扫描页；
    没有 max_bytes/8 MiB 页选择；
    `event.detail` 缺失/非法 event_id ->
    `event_not_found`；缺失会话 -> `session_not_found`。展示投影
    （snapshot/history/show）返回完整展示 unit：正常语义字段不裁切，
    大 `media_base64` 以 `media_ref` 表示；原始完整 payload 用
    `event.detail` 读取；`event.since` 与 `event.detail` 保持完整原始
    payload（不形成第二内容源）。
    只读轮询/中断重连：每次 durable 读取按需打开只读 journal 并在返回/失败后
    关闭；reader 无跨调用状态、不注册 lease/锁；调用方保留返回的
    `next_cursor`/`before_cursor` 即可在中断或重连（新 `HarnessService` / 新
    read handle）后无重无漏续读；中间读取失败（数据损坏/读取异常）统一
    `session_corrupt` fail-visible 且关闭连接，后续重试/重连恢复；不自动
    rebuild/写索引。
    跨进程语义：SQLite 只读连接经 WAL `mode=ro` 读已提交事务（writer 活跃/
    未提交不阻塞且不可见；提交后再次轮询可见；writer 崩溃遗留的未提交 WAL
    帧同样不可见）；不持/不抢 lease；meta 缓存缺失/损坏时以 DB 状态为准
    且不重建缓存；不新增 activity persistence/schema、不引入 Host daemon/IPC/
    第二 runtime/第二真源；只读视图不承诺跨进程 live 运行态（队列/在途/
    审批/驱动/实时成本均不可用，按上表 fail-visible）。File 后端只读 journal
    不写盘；`state/show/snapshot/history/since` 依赖现有 `events.jsonl.index`
    （缺失/损坏 fail-visible `session_corrupt`，不自动 rebuild/写索引），
    `event.detail` 可只读流式查单事件；不承诺跨进程实时快照一致。
    子代理示例（与普通 session 同一入口；按 child id 读取，`live` 行为由
    Host 是否已注册该 child runtime 决定；读取 parent/child 均不
    acquire/release 任一 writer lease，不影响 writer runtime/lease）：

    ```python
    from deeparche.product.harness import HarnessService, SessionReadHandle, SessionRef

    service = HarnessService(work)
    child = service.session.read(SessionRef(work, child_session_id, 0))
    assert isinstance(child, SessionReadHandle)
    state = service.session.state(child)
    assert state.info.agent_kind == "subagent"
    assert state.info.parent_session_id == parent_session_id
    ```

  - **Layer B live observer**（Host 已打开该 session 的 runtime ⇒
    `session.read` 返回 `live=True` / `runtime_attached=True`）：复用现有
    `Attachment.role="observer"`（多 observer、无 writer lease、无 controller、
    不增加 tools/model/runtime 装配）；支持上述 durable 方法（`event.*`/
    `session.state/show` 走该 runtime 单源，`session.state.runtime` 给出 live
    投影）以及现有只读 Harness API（按上表，observer 权限）。controller-only
    方法 live 句柄统一 `read_only`；所有 mutation 统一 `read_only`；
    `session.get(read_handle)` 仍 `read_only_unsupported`，`attachment.list/
    storage/cleanup` 仍 `unsupported_capability`。若 live observer 的底层
    attachment 因 controller 转移等不再为 `observer`，读取路径 fail-closed
    `permission_denied`；read handle 自身不暴露 attachment/lease/owner，也不
    能发起 controller 转移或任何写操作。live observer 的
    `session.close(read_handle)` **只 detach 自身 observer attachment**：
    不释放 writer lease、不关闭/不影响 writer runtime 与其他 observer；重复
    close 或已失效句柄 fail-visible。Host 无 runtime 时 `session.read` 始终
    返回 Layer A `live=False`，不暗开 runtime。子代理 session 就是普通 session：
    Host 已注册其 runtime 时可 live observer，否则按同一 `session.read` 走
    durable。
- `session.list(workspace_ref, *, view="main", limit=50, cursor=None)` ->
  `PageResult[SessionInfo, SessionPageMeta]`：cursor 分页 + 诊断
  （`skipped`/`legacy_ids`/`errors` 在 typed meta）保持；
  稳定排序 `(命名优先, last_active 倒序, session_id 升序 tie-break)`；
  `limit` 必须为 1..500 正整数（无 `limit=0` 全量语义），非法/跨工作区/
  跨视图 cursor 或超限 fail-visible；`total_known` 为视图过滤前的有效会话数。
- `workspace.list(*, limit=50, cursor=None, include_session_count=False)` ->
  `PageResult[WorkspaceInfo, EntityPageMeta]`：置顶优先 + `workspace_id`
  tie-break；默认不扫描会话目录（`session_count=None` 且
  `session_count_state="not_requested"`）；`include_session_count=True`
  时明确 `known`（int）/`unreadable`（None，不猜测 0）；`session_count=None`
  与不可读/未请求由 `session_count_state` 区分；非法 cursor/limit fail-visible。
- `workspace.sessions(workspace_ref, *, view="main", limit=50, cursor=None)` ->
  `PageResult[SessionInfo, SessionPageMeta]`：与 `session.list` 同形同源
  （同一 SessionService 目录/排序/游标/诊断单源），不再只做 `rows[:limit]`；
  旧无界 `workspace.tree` / `WorkspaceTreeInfo` 已移除
  （工作区列表 + 工作区会话页组合）。
- `WorkspaceService.list/tree` 与 CLI `/workspace list|tree`：`list` 真实
  cursor 分页；`tree` 删除，`/workspace tree` 改为工作区分页 + 每区
  有界会话摘要（默认每区 5 条，可用 `--limit/--cursor` 翻工作区页）；
  不构造全工作区×会话树，不新增持久 workspace index。
- `turn.submit/run/stream(handle, text, *, attachments=None,
  attachment_media=None, media_parts=None, ...)` 复用既有 InputQueue +
  `run_turn` 单源：用户文本入队后由单消费者驱动，逐条产出 `DisplayEvent`
  （token/display 增量、工具/压缩/审批事件）；`on_approval` 是单参
  `ApprovalInfo` 审批回调，媒体与用户消息 ts 原样透传。`attachments` 是
  **有序 attachment_id 数组**：只接受当前 session、ready、未绑定；绑定一次后
  不可 drop/cleanup；`attachment_media="path"`（默认）只为所有附件生成一次
  模型文本路径块；`"auto"` 在 turn 组装期按当前模型 capabilities 额外生成
  media_parts（路径块始终保留；不支持的 modality 回退路径块，不伪造 part）。
  `media_parts` 仍是独立显式参数。不建立第二 loop/queue；迭代器 `close()`
  （含未开始迭代时）会取消当前回合并等待 worker 收口，回合异常以
  `HarnessError` 可见抛出。
- `turn.stream(...)` 返回带 `accepted: TurnAccepted` 的流对象——入队在返回
  流对象前完成，`accepted` 立即可见；现有 `for ev in stream` / `list(stream)`
  迭代用法不变（不重复入队、不产生第二事件时间线）。
- `turn.drive(handle, item_id, *, on_event=None, on_approval=None,
  emit=None, notice=None, confirm=None, select=None, render_history=None)`
  驱动**已入队**条目（不 enqueue）：驱动前经
  `InputQueue.claim_head` **原子认领**（队首校验与置 in_flight 同一锁，
  并发 remove/clear 不得让它消费非目标条目）；非队首/在途/不存在 →
  `queue_not_ready`（不跳队）；`user_text` 复用既有事件流产出
  `DisplayEvent`、`command` 复用既有命令 handler 返回 `QueueItemResult`
  （`ok/result/error/cancelled/status`，命令上下文回调与 `command.execute`
  同源注入）；submit 条目无 drive 槽 ⇒ 可见 warning 后由 drive 直接接管
  事件（不空流静默）；stream 条目（一次性直连回调）拒绝二次 drive；
  `accepted.ts` 取目标条目真实受理 ts（不以空字符串冒充）；`close()`
  只取消本 driver 自己的回合。
- `turn.run(..., on_event=None)` 原样透传 `ProductRuntime.run(on_event=...)`；
  timeout/error/cancelled 语义不变。
- **单 driver**：`turn.stream` / `turn.drive` / `turn.run` 都是 driver，同会话
  同一时刻最多一个（进程内 lease，不持久化/不跨进程）；第二个 driver →
  `HarnessError("turn_busy")`。`turn.status().driver` 只读投影当前 driver
  （`kind` + `item_id`）。
- `queue.create(handle, kind, payload, *, source="api", attachments=None,
  attachment_media=None)` / `queue.get(handle, item_id)` /
  `queue.list_items(handle, *, limit=50, cursor=None)` /
  `queue.list(handle, *, limit=50, cursor=None)` /
  `queue.update/remove/clear` 是 InputQueue 的公共 CRUD（唯一业务
  队列；不暴露 InputQueue/process_until）：
  - `create` 只接受 `user_text` / `command`（`confirm`/`cancel` 是控制消息，
    渠道创建 → `queue_kind_forbidden`）；`user_text` 与 `turn.submit`
    **共用同一用户文本入队原语**（附件准备/payload/槽/enqueue/失败回滚），
    支持 `attachments`/`attachment_media`；`command` 不接受附件；返回
    `QueueAccepted`（accepted/item_id/queued/ts/error/kind）；队列满沿用
    max_depth 拒绝；
  - `get` 包含 pending 与 in_flight（`QueueItemInfo.in_flight` 标记，
    含 `enqueued_at`/`ts` 与 payload 单源的 `attachments`（attachment_id/
    display_name/media_type/size_bytes/status）/`media_parts`（type/
    mime_type）摘要——不暴露路径实现、base64 或 TurnInput）；in_flight
    只读，不可 update/remove/clear；
  - `list`/`list_items` 收敛为同一 canonical typed 分页
    `PageResult[QueueItemInfo, QueuePageMeta]`
    （`items` = `tuple[QueueItemInfo]` 与 `get` 同一形状；`page.next_cursor`/
    `page.has_more`/`page.depth` 精确；稳定 keyset 入队序 `(seq, item_id)`；
    `limit` 默认 50、上限 500，`limit<=0`/非法/跨会话 cursor fail-visible；
    不保留 legacy pending dict 行/无界返回）；`update/remove/clear`
    仅作用于 pending 业务项（observer 写拒绝；空文本拒绝；remove/clear
    同步清理 drive 回调槽）。
- `approval.publish(spec)` / `approval.wait(ticket, *, agent_id="", audit=True)`
  是审批**请求方侧** transport 公共面：`ApprovalRequestSpec` →
  `ApprovalTicketInfo` → `ApprovalDecisionInfo`；复用
  `approval_pending.build_request/publish_request` 与
  `resolve_decision`（注册点优先 → `FileApprovalBus` 同步桥）单源。
  工具审批必须复用确认身份（`request_id`/`args_hash`，缺一即
  `invalid_argument`）；`timeout`/`cancelled` 不降级为 deny；
  `wait` 默认用 `audit_decision` + `audit_approver_for` 单源落审，
  `audit=False` 仅供已有 ApprovalPort/terminal 审计 owner 的路径
  （避免同一决策双审计）。`approval.list(handle, *, limit=50, cursor=None)`
  -> `PageResult[dict, EntityPageMeta]`：local+bus 合并去重、
  同一 `ApprovalView` DTO 行形状/presenter 优先级（bus transport 事实优先）、
  稳定 keyset `(created_at, request_id)`、`limit` 1..500 正整数/非法 cursor
  fail-visible；`approval.get(handle, request_id)` 按 id 直接查 local/bus
  （不扫描全部待决列表）；`approval.decide` 仍走既有统一决定/审计单源
  （不新增第二审批/审计存储）；harness 不暴露 `FileApprovalBus`。
- `approval.audit_local(*, work_dir=None, tool_name="", decision="",
  summary="", approver="user", session_id="", request_id="")` 是本地
  （TTY）确认决策的审计公共面：不发布审批总线，只经 `audit_decision`
  单源落审；字段与旧 CLI 直连一致（`what` = 命令名/工具名，摘要 = 问句/
  参数，approver 默认 `user`）。CLI 本地路径不再直连
  `approval_pending.audit_decision`。
- `config.backups(handle, *, limit=50, cursor=None, target="deeparche")`
  -> `PageResult[dict, EntityPageMeta]`：备份记录
  `{name, mtime, size}`（不含绝对路径）；稳定 keyset `(mtime, name)` 倒序、
  备份名唯一 tie-break；`limit` 默认 50、上限 500，`limit<=0`/超大/非法类型
  与非法/跨工作区·target cursor fail-visible；备份目录/文件格式/保留策略/
  restore 语义不变；单次无界返回已移除。CLI `/config backups [--ids]
  [--limit N] [--cursor C]` 同步改为分页渲染；`/config restore` 补全与
  `/config show|set|unset|restore` 内部候选遍历为显式分页循环（不隐式全量）。
- `capabilities(handle)` 保持**单次完整控制快照**（`CapabilitiesInfo`；
  `CommandDirectory.from_capabilities` / media / CLI 运行需要完整数据），
  `agents.options(*, work_dir=None, toml_config=None)` ->
  `CompletionView[AgentInfo]`（mode="complete"；`/agent` 补全每次按键需要
  完整集合；每次调用用 `discover_agent_options` settings + discovery +
  options 单源重扫目录并应用调用方当前会话
  `[agents].directories / directories_mode`；`work_dir` 缺省 = facade
  工作区；`toml_config` 缺省 = 空配置默认锚定——不重新 load
  deeparche.toml）。无 cursor/limit，不套 PageResult；`capabilities().agent_options`
  仍是命令边界快照，与 live `agents.options` 不构成第二预设源。
  `config.sections` / `config.keys` -> `CompletionView[str]`（mode="complete"；
  完整键/节候选，无 cursor/limit，不套 PageResult）。
- `input_history.list(handle, *, limit=None)` -> `BoundedView[str]`：
  读取工作区输入历史最近 `limit` 条（不进入模型上下文）；`bound` =
  **[display].input_history_max（默认 200 条）**；`total` = 当前存储条目数；
  `complete=False` 仅表示按 `limit` 截取了最近 N 条；`input_history_max_bytes`
  （默认 1MB）仍是文件硬上限；非无界集合，不做 cursor 分页
  （与 `ProductRuntime.input_history` 同源）。
- `media.capabilities(model, *, config=None, model_map=None)` 用
  `resolve_model_config` + `media_capabilities` 投影 modalities；
  `media.build(images=..., audio=..., video=..., capabilities=...)`
  复用既有 `build_media_parts`：支持模态编码；纯文本/不支持 modality
  返回 `media_path` 路径引用块（不伪造编码）；输入错误可见进入
  `errors`；返回 `MediaBuildInfo`。CLI/渠道经此入口构建媒体（E4 迁移后
  不直连 `orch.service.media` / `orch.model_config`）。
- `input.attach(handle, filename, media_type, content)` 流式落盘对话输入附件
  （`<sessions_dir>/<session>/attachments/uploads/<attachment>/<safe_name>`；
  safe_name/原子写/sha256/不覆盖；禁止 symlink/路径穿越）。`input.drop` 只
  删除 ready/unbound；`input.storage` 只读统计；`input.cleanup` 显式清理
  未绑定附件，默认 `dry_run=True`、`confirm=True` 才执行。默认
  `auto_cleanup=false`、大小/数量/TTL=0；bound 永不自动删；
  `session.delete` 随会话清理本地附件。`input` 不是通用文件管理器。
- `command.execute(handle, text, *, emit=None, confirm=None, select=None,
  render_history=None)` 复用既有命令注册表/handler/审计单源，返回
  `CommandOutcome`：`ok` / `output` / `request_run` /
  `last_command_result`（稳定投影）/ `session_ref` / `new_handle` /
  `cancelled` / `status`（`completed|cancelled|session_changed|failed`）。
  命令改变会话（`/new`、`/sessions resume|fork`、`/cd`、`/workspace use`）
  时由 HarnessService 失效旧 attachment、把 Host registry key/writer lease
  迁到新 `SessionRef` 并返回新句柄；未改变会话时两者为 None。用户取消
  （confirm/select 被拒）`ok=True` 但 `cancelled=True`、**不产生**会话
  变更/新句柄（取消 != 成功换会话）。
- `bootstrap(work_dir=None, *, provider=None, model=None)` 返回只读
  `BootstrapInfo`（work_dir/config/source/provider/model/protocol/thinking/
  trust/config_paths）：不建 runtime/journal、不写盘，复用 `load_config` /
  `resolve_config_source` / `load_providers` / `select_model` /
  `resolve_model_config` / `WorkspaceService.trust_status` / `config_paths`
  单源。启动前展示/校验只读投影用它，不实例化 `ProductRuntime`。
- `startup(handle)` / `capabilities(handle)` 是启动台只读投影：provider/
  model/protocol/endpoint/thinking/agent/sandbox/trust + pricing_source/
  subagent_configs/subagent_policy/trust_paths（`ConfigPathInfo` 投影）/
  snapshot_unavailable_reason + tools/commands/skills/mcp/presets/
  compaction/user_tools/agent_options（`AgentInfo`）/model_efforts
  （`ModelEffortsInfo`：当前模型 + 可用档位）/providers（`ProviderInfo`，
  无凭证）/media（`MediaCapabilities`：模型 modalities + 渠道
  `attachment_media`）；返回 `StartupInfo` / `CapabilitiesInfo` 稳定 DTO，
  不暴露 `ProductRuntime` 或内部装配对象。`trust_paths` 与
  `product.orch.workspaces.config_paths` 同源；`snapshot_unavailable_reason`
  与旧 CLI probe 同源（`components.snapshot_unavailable_reason`）。
- `event.snapshot/history/since/detail(handle | SessionReadHandle, ...)`：
  runtime 路径走 `ProductRuntime` 单源；`SessionReadHandle`（Layer A durable）
  走同一完整展示投影（InteractionUnit 页）/事件端口只读适配
  （无 runtime/tools/lease/写盘）；Layer B
  live observer `SessionReadHandle` 解析为其 observer attachment 后走 runtime
  同一单源（`detail` 完整未裁剪；`since/stream` 原始完整 payload）。
  `event.detail` -> `EventEnvelope`：经
  `journal.get_event` 端口单源读取单个完整原始事件（payload 不裁剪；
  不重放全历史；只读不写盘/不改 runtime）；不存在/非法 event_id ->
  `HarnessError("event_not_found")` fail-visible。`event.since`/`event.stream`
  保持原始完整 payload（`event.stream` 不在 durable 句柄支持矩阵内）；
  `event.snapshot`/`event.history`/`session.show` 展示记录共用完整展示投影
  （items 只含完整 unit；limit = unit 数 1..100；没有 max_bytes/8 MiB 页
  预算；cursor 只落 unit 边界；见《分页契约 v2》）。
- `event.stream(handle, cursor, *, limit, max_batches, idle_timeout, poll_interval)`
  复用 `EventLog/events_since` 单源，返回
  `Iterator[PageResult[EventEnvelope, EventPageMeta]]`：默认有限消费，
  `idle_timeout` 允许轻量轮询等待新事件，生成器支持 `close()` 提前终止；
  不建立第二事件总线/cursor 语义，不含网络传输。
- `event.targets(handle, *, limit=100, before_seq=None)` 返回
  `PageResult[TargetRow, EntityPageMeta]`（items 为可见 user turn start 行，
  page.next_cursor/page.has_more）：索引分页
  （`limit` 1..500 正整数，默认 100；`limit<=0`/超大 fail-visible）；
  与 `event.history`/fork/revert 共用 `TimelineVisibility`/`TimelineIndex`
  可见性单源；首查不构造完整事件列表。
- 公共值对象：`SessionRef` / `Attachment` / `ApprovalInfo`（复用
  `product.api.display`）、`ApprovalRequestSpec` / `ApprovalTicketInfo` /
  `ApprovalDecisionInfo`、`BootstrapInfo` / `ConfigSourceInfo` /
  `WorkspaceInfo` / `WorkspaceBinding` / `SessionInfo` / `SessionDetail` /
  `SessionState` / `SessionRuntimeState` / `SessionHandle` / `SessionReadHandle` /
  `StateAccessService` / `StateRecord` / `StateChange` /
  `StateWatch` / `StateWatchHub` / `StateWatchConfig` / `TurnAccepted` /
  `TurnStatus` /
  `TurnResultInfo` / `QueueAccepted` / `QueueItemInfo` /
  `QueueItemResult` / `CommandOutcome` / `CommandResultInfo` /
  `StartupInfo` / `CapabilitiesInfo` / `AgentInfo` / `ModelEffortsInfo` /
  `ProviderInfo` / `MediaCapabilities` / `MediaBuildInfo` /
  `InputAttachmentRef` / `InputStorageInfo` / `CleanupInfo` / `TurnInput`；
  分页值对象：`PageResult` / `PageMeta` / `PageCursor` / `EntityPageMeta` /
  `SessionPageMeta` / `QueuePageMeta` / `CostPageMeta` / `EventPageMeta` /
  `InteractionPageMeta` / `InteractionUnit`；
  非分页视图：`BoundedView` / `CompletionView` / `MetadataView`；
  错误统一 `HarnessError(code, message, details)`。
- `SessionHandle` 只含稳定 DTO 与 writer lease 标识；`open/resume/create/fork`
  不返回 `ProductRuntime` / `CommandContext`；controller attachment 只能由
  `open/resume/create/fork` 的 writer lease 路径创建；现有 observer 经
  `attachment.attach`，按 `session_ref` 的 live observer 经 `session.read`
  创建并复用同一 observer attachment 权限模型。
- 运行时 attachment 的 list/storage/cleanup 与 turn idempotency 显式返回
  `unsupported_capability`（`UNSUPPORTED_CAPABILITIES` 同源），不伪造；
  对话输入附件归 `input.*`（InputAttachmentService 单源）。网络
  HTTP/SSE/Auth 不属于本 PyAPI，CLI/Channel 迁移由后续任务承接。

### 工具状态只读访问（State Access——PLAN-000469）

`HarnessService.state` 是**工具持久化 `.state/` 的唯一渠道只读面**，供
WebUI/渠道读取 todo/goal 等工具自己落盘的状态；不把业务字段解释放进
Harness，也不建立第二套状态实现。

```python
service.state.list(session_ref) -> MetadataView[StateRecord]
service.state.read(session_ref, namespace) -> StateRecord
service.state.watch(session_ref, namespaces=None, *,
                    include_initial=True) -> StateWatch
```

`session_ref` 是 `SessionReadHandle`（durable 或 live observer）或经现有
session catalog 校验的 `SessionRef`。

稳定 DTO / 订阅对象：

- `StateRecord(namespace, schema, updated_at, data, size_bytes, revision)`：
  `read` 的 `data` 是工具 JSON；`list`/`watch` 恒为 `None`；`revision` =
  原始文件字节 sha256（变更检测坐标）。
- `MetadataView[StateRecord](items, total)`：`items` 按 namespace 升序、
  metadata-only；`total == len(items)`；没有 cursor/limit，不套 PageResult。
- `StateChange(kind, namespace, schema, updated_at, size_bytes, revision,
  records)`：`kind` 仅 `snapshot|updated|deleted`；`snapshot` 的 `records`
  为 metadata-only 的 `StateRecord` 元组，`updated`/`deleted` 的 `records`
  为空；任何事件都不含完整 `data`。
- `StateWatch`：迭代器 + `close()`/上下文管理器；`next(timeout=None)`；
  `close()` 幂等；关闭后未消费队列仍可读完再 `StopIteration`；扫描失败
  在下一次 `next()` 抛 `HarnessError`（如 `state_corrupt`）。

语义与边界：

- **只读 / write-absent**：`StateAccessService` 只有 `list/read/watch` 三个
  公共方法；没有 `write`/`delete`，不提供通用状态写入。工具写语义仍归
  `product.tools._state.ToolStateStore` 的所属工具。
- **权限/会话校验**：裸 session_id、跨会话任意路径、路径穿越/非法
  namespace 均 `invalid_argument`；会话存在性经现有 session catalog
  （`session.get`）校验。`list`/`read`/`watch` 共用同一只读句柄校验，
  不因入口放宽：durable 句柄只做结构与 catalog 校验，不要求
  runtime/observer attachment 在线；live `SessionReadHandle` 复用
  `_resolve_live_read`——handle 注册身份、runtime 打开、attachment
  存在且 role=`observer`、attachment/runtime generation 一致；closed/
  伪造/attachment 失效/generation 变化按 `read_only_live_unavailable` /
  `attachment_not_found` / `stale_generation` / `permission_denied`
  fail-visible（`details.method` 标注入口）。`SessionRef` 非零 generation
  与已知 runtime 当前代不一致同样 `stale_generation`。不打开/创建
  runtime、不 acquire writer lease、不增加 attachment。
- **事件语义**：`watch` 不写 EventLog、不产生 `sys_*`/模型事件、不进入
  `build_messages`/上下文，也不自动推送 WebUI。变更检测由**进程级共享
  `StateWatchHub`**（`get_default_state_watch_hub()`）提供：每进程一个轮询
  线程（不是每订阅一个），每 tick 每个有订阅的会话只 scan 一次；订阅 key =
  canonical 会话 `.state/` 目录 + namespace filter，`work_dir` 只是会话存储
  根、不是订阅 key；同进程多个 `HarnessService`/`StateAccessService` 共享同一
  Hub，同 `work_dir` 的多进程各自独立 Hub、只经文件系统感知变化（无跨进程
  共享内存/IPC）。每订阅独立 snapshot/baseline；首项是 `snapshot`
  （`include_initial=True`）；snapshot 与 baseline 之间的真实变化按 revision
  去重后发 `updated`/`deleted`；无订阅者（无 `StateWatch` 实例或已
  close/回收）停止轮询线程。
- **watch 生命周期绑定**：每个订阅绑定创建时的 `SessionReadHandle`/
  `SessionRef`，每 tick 扫描前执行该订阅独立的 `validity_check`。handle
  close、attachment/observer 失效、generation 变化、会话删除/移动 ⇒ 该
  订阅在下一次轮询收到 `read_only_live_unavailable` / `stale_generation` /
  `permission_denied` / `session_not_found` 等可见错误并停止；**不自动
  rebind** 到新路径/新 generation；兄弟订阅与其他会话继续。调用方必须
  close 失效 watch，并在重新 `list`/`read` 后显式重新订阅。
- **合并 / 不可重放**：每订阅队列按 namespace 只保留最新待发 revision；
  快速连续写会**合并中间写**（中间迁移不保证逐条可见；watch 不是 ordered
  transition log，也不承担迁移审计）。watch 没有 replay/cursor/补发：
  断线、重连或进程重启必须重新 `list`/`read` 建立快照后再订阅；watch
  不替代 EventLog，也不形成第二内容源。
- **read 语义**：`read` 返回调用时刻**最新**的记录与 `revision`，不是
  `snapshot@revision` 历史快照；不保存历史 revision，也没有回读旧内容的
  接口。`revision`（文件字节 sha256）只用于变更检测/去重；需要更强一致性
  时由调用方比较 revision 后重新 `read`（未来若需 CAS 另立设计，不属于
  当前契约）。
- **性能与调用模型**：单 Hub 线程每 tick 按会话**串行** scan（同一会话
  scan 另有锁）；一个慢会话/慢 `scan()` 会推迟后续会话的本次 tick，不是
  跨会话并行或严格隔离；订阅大量后台会话或超大 `.state` 时需评估该边界。
  `StateWatch.next(timeout)` 是**同步阻塞**迭代器；异步框架需自建线程/
  队列/超时适配。WebUI 的 SSE/WebSocket、多标签广播、面板生命周期与异步
  调度均属下游适配职责；上游只提供本地只读迭代器，不提供渠道/传输协议、
  不自动推送。
- **资源保护与配置**：进程级 `StateWatchConfig` 默认
  `max_subscriptions=8192`、`max_sessions=1024`、`poll_interval_s=0.5`
  （具名常量单源）。上限是保护线（不是正常限流），超限 =>
  `HarnessError("state_watch_limit")`，details 含 `scope`/`current`/`max`，
  已有订阅继续工作；接近上限 warning 每个维度只发一次。配置只读**用户级**
  `~/.deeparche/deeparche.toml` 的 `[state_watch]`
  （`load_state_watch_config`）；`work_dir` 本地同名节不是第二真源（不生效）。
  测试/嵌入宿主可显式构造 `StateWatchConfig` 注入
  `StateWatchHub`/`StateAccessService(hub=...)`；`reset_for_tests` 替换进程级
  默认 Hub。
- **读取面**：`list`/`watch` 只列 `.state/` 顶层可见普通 JSON（忽略点开头
  tmp/hidden、子目录、符号链接、当前后缀之外的文件；文件名必须按 key
  规则原样可反解）；`read` 的 namespace 经 `safe_tool_key`。文件缺信封 /
  非 JSON / 缺 `schema` / `updated_at` 非法 => `state_corrupt`（可见失败，
  不静默跳过，不自动迁移/重建）；错误 message/details 不回传文件系统路径。
- **区别**：`session.state`（`SessionState`）是**会话运行态/索引投影**
  （info/seq/compaction/view_epoch/计数/runtime 投影）；`service.state`
  是**工具持久化的 `.state/` 数据**。两者不互相替代，也不共享存储。

`.state` 格式/迁移不在本 API 内：State Access 只读当前契约文件；缺字段的
旧文件按当前契约 `state_corrupt`（零兼容口径）。

## 产品·process（auth/config env——2026-12-09 E3）

`deeparche.product.process` 是**进程组合/管理面**（DEC-000126 D1/D4/D6）：

- `config_env.py`：config/env 管理入口——`resolve_work_dir` / 来源判定
  （`resolve_config_dir -> ConfigDirInfo` 公共投影，不暴露内部 ConfigSource）/
  `resolve_session_config` / bootstrap 目标解析与展示 / `load_env` /
  `load_config` / `init_config`；全部复用 `product.config_path` /
  `product.orch.config` / `product.orch.env` / `orch.actions.config` 单源，
  **不新增第二配置源**，也不复制解析或写入实现。
- `auth.py`：auth 管理面——provider 状态识别、凭证/TOML 写入事务、失败
  回滚与审计（`ConfigManager.set_env_ref` / 原子写 / `orch.env.write_env_value` /
  `orch.approval.log_auth` 单源）；CLI（`product.cli.auth`）只负责交互、
  输入、提示与确认。
- `launch_host.py`：非 CLI 渠道宿主生命周期单源（`--channel` 走本层）。
- CLI 启动：`cli/main.py` 经 **`harness.bootstrap`** 读取启动前只读事实
  （config/source/trust）；来源层 `.env` 必须先加载再读配置。启动台
  CONFIG 分区的层状态/生效层级取 **harness `startup.trust_paths`** 投影，
  不重新读盘。
- 硬边界：auth/env 不进入 `product.harness`（任何渠道都不得经公共面写
  凭据）；CLI 业务不直接 import `product.orch.config` / `orch.env` /
  `orch.actions.config`；`display`/`process`/`auth` 的例外由最终守卫
  （E6）显式登记。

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

**New / `/sessions fork` approval 重绑（M1.2e）**：`/new` 用新 session id + 新 root
SessionScope/service，绑定 new context/loop；`/sessions fork` 用新 session id
+ 新 root scope/service，复用同一 loop、绑定新分支 Context；两者旧 service
先 close、旧 loop/context 的 port 置空（同对象时由新 service 覆盖），默认
不复制旧 pending。`FileApprovalBus` request/decision、`sys_approval.session_id`
与 audit.log 均使用新 session；新 scope close 只收口新 pending，不波及旧
会话。

**会话时间线分支（PLAN-000399，2026-12-06）**：唯一领域入口
`SessionBranchService`（`product/orch/session_branch.py`）；命令面与
`ProductRuntime` API 共用同一 plan/commit/undo 实现，不得各自实现切点。
坐标只用 `event_id`/`seq`（不读 `messages_log`/`view_count` 反推）。

- `/sessions fork [event <user_event_id>]`：无 event = 父会话**完整物理复制**
  + 新 session id（events/messages/cost/usage_ledger/checkpoint/sidecar/
  name/created_at 与父一致；父会话与工作区不变）；event = cut-before 的
  **物理 prefix snapshot**（只复制 `seq <= boundary` 的事件/成本/usage/
  checkpoint，target user event 及其后不进入；sidecar/当前配置按会话
  当前状态复制，不参与事件时间旅行）。event 目标须存在→可见→
  **user turn start**；assistant/tool/control/residual 与 notice/compaction
  均为 `target_not_user_turn`（不静默映射）。前缀必须 settled（未配对
  tool call ⇒ `prefix_not_settled` fail-visible）；终止 task 子会话复制并
  remap，in-flight task 不继续。`session.json.fork` 独立于 subagent
  parent/root；`cost_policy=own`（fork 成本归新会话自己的累计）。
- `/sessions revert status | undo [n|all] | <context|both|files> event <user_event_id> |
  <context|both|files> turn <n> | <context|both|files> checkpoint <label>`：
  scope 必须显式且在最前；旧顺序（目标在 scope 前）不再解析。
  `event` 为 user turn start 的 cut-before，`turn` 按用户轮次，
  `checkpoint` 沿用独立保存点语义；文件恢复默认 **turn delta**：
  `turns` 条目 = `{seq, start, end, files, status}`（每轮开始/结束各记录
  一次完整树；文件回退只用该轮 `start→end` diff 的文件组，不默认完整树
  checkout、不跨 gap/轮合并）；`checkpoint` 用其 `hash` + 段内 complete
  turns 文件并集。gap/空 hash/旧 turns（缺 start/end/status）= 文件回退
  **可见失败**；禁止 nearest/事件派生 fallback（0 兼容）。
  `revert_stack` 条目 schema=2（旧条目缺 schema ⇒ undo fail-visible，
  不做 legacy）。文件变更前先持久化 `revert_journal`（prepared/committed/
  recovery_required）；resume/open 与下一次 revert 先恢复或标记；
  `sys_branch` 已落盘但栈未保存时由 journal 补齐（F5b）。
  目标解析顺序 =
  会话激活→存在→可见→user turn start；event target 稳定 code =
  `target_not_found` / `target_not_visible` / `target_not_user_turn`。
  empty undo stack = no-op / `performed=False`（不新增 not_undoable）。
- event fork 后旧 journal flush 关闭，新事件只写新 session；旧 session
  索引/事件不变。无 EventJournal 的 pending 空会话保持 `/sessions fork`
  `unavailable`、`/sessions revert` `revert_failed`，不得误报 target 错误。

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

## 底座内部分层与平台存储公开能力（追加：PLAN-000453 Phase 0 / DEC-000141——2026-12-16）

> 本节是**追加契约章节**，不删除、不改写上文任何既有契约；与「平台·core / llm /
> orch / builtin」及「会话存储端口与字段权威」并用。上文既有模块/符号清单仍是
> 稳定面；本节补充底座内部分层口径，以及 Phase 0 能力分诊后拟公开的存储能力
> 设计。实现由 OUT-000732..735 分批落地；落地前不得被产品当作既有 API 使用。

### 1. 底座内部分层（DEC-000141）

```text
Platform Kernel = core / llm：
  纯机制/协议/通用成本基础；零具体产品约定。
Platform Orchestration = orch / builtin：
  面向各种产品的通用会话/编排/通用工具层；
  可承载通用产品属性（session/fork/transcript/cost/checkpoint/subagent 等），
  不属于具体产品；不得含产品路径/配置/策略/动作/UI。
Product = product/*：
  产品化封装与约定（配置/路径/agents/actions/CLI/API/host/channels/UI/migration）；
  可二次封装平台公开接口（DTO/门面/factory 等产品化封装合法，不视为第二实现），
  不得绕契约直接操作平台物理存储或私有符号。
通用产品设计可上收 orch 并公开契约；具体产品约定留 product；
平台不得 import product；协议入口 protocols 只依赖 core，不是内核链路。
```

### 2. 能力分诊原则（实践反作用）

```text
产品调用平台私有/未列能力，先分诊：
  通用、跨产品、被多个后端/产品需要 -> 上收为平台通用能力并登记公开契约；
  产品专属/旧版本格式/UI/策略/配置 -> 留 product；
  直接 sqlite3 / session.db 物理 schema / PRAGMA / 物理表 SQL / 平台 File staging
    直写 -> 不是应暴露的通用能力；由平台公开存储 API 负责。
产品对平台公开接口的 DTO/门面/factory 二次封装合法，不视为第二实现。
```

### 3. 存储写入 DTO（OUT-000732 实现；本节先定字段权威）

```text
SessionMetaWrite（A 类全字段；与 session_meta 一一对应）：
  session_id / name / role / agent_kind / parent_session_id /
  root_session_id / depth / agent / fork_parent_session_id /
  fork_root_session_id / forked_from_event_id / forked_at_seq / fork_name /
  created_at / last_active / message_count / count_is_estimate
SessionStateWrite（B 类）：
  system_prompt / system_spec（dict|None）/ checkpoint（dict）
SessionDerivedWrite（D 类）：
  cost_data（dict；事件投影缓存，可从 C 重建）
SessionSnapshotWrite = SessionMetaWrite + SessionStateWrite + SessionDerivedWrite
```

写入语义：

```text
SessionStore.write_session_snapshot(session_id, snapshot)：
  A/B/D 单事务整行 upsert（JSON 字段原子写；保留 C 事件不动）；
  成功后刷新 A cache；失败回滚（DB/File 无半写）。
SessionStore.update_session_meta(session_id, *, name=UNSET, role=UNSET,
                                 last_active=UNSET, message_count=UNSET,
                                 count_is_estimate=UNSET)：
  局部更新；UNSET=保留旧值；未知字段拒绝。
现有 save_index：
  保留为生命周期/UI 索引写入入口；后续可增加可选 role/last_active 参数
  （None=保留/新建默认），不改变既有调用语义。迁移/导入/fork 的新格式写入
  用 SessionSnapshotWrite，不直接 SQL。
```

### 4. SessionMeta 派生与安全布局/校验

```text
公共派生（纯函数，不读盘；输入语义子对象，不暴露旧索引形状）：
  derive_session_identity(checkpoint: Mapping) -> SessionIdentity
    （agent_kind / parent_session_id / root_session_id / depth / agent）
  derive_session_fork(fork: Mapping | None) -> SessionFork
    （fork_parent_session_id / fork_root_session_id / forked_from_event_id /
      forked_at_seq / fork_name）
  new_session_id() -> str（12 hex；唯一 id 分配单源）

安全 id/布局/校验（SessionStore 方法；OUT-000732 实现）：
  validate_session_id(session_id) -> str（非法 ValueError）
  session_layout(session_id) -> SessionLayout
    （session_dir / attachments_dir / native / legacy_file / exists）
  inspect_session_storage(session_id) -> SessionStorageInspection
    （backend ∈ sqlite|file|legacy|missing；db_schema_version；
      meta_format / meta_schema_version；meta_cache ∈ ok|missing|stale|invalid；
      wal_pending；user_version）
  validate_session_storage(session_id, *, expected_id=None)
    -> SessionStorageInspection
    （校验 schema/user_version/索引/视图/FK/WAL/meta cache；失败 fail-visible）
  repair_meta_cache(session_id) -> bool
    （从 DB 权威重建 A cache；幂等）
```

约束：

```text
产品不得 import DB_FILENAME / META_FILENAME / META_FORMAT / META_SCHEMA_VERSION /
DB_SCHEMA_VERSION / _safe_id 等原始私有常量；一律经上述公开 introspection/
layout 能力。SessionLayout 只给安全路径事实，不暴露 SQL/schema 连接；产品不得
据此直接写物理表。legacy_file 只表示“检测到 0.50.10 旧 File 目录”，运行时仍
fail-visible；旧格式解析产物仅由产品迁移工具读取。
```

### 5. typed fork mutation / staged read / event transform

```text
File + SQLite 共同合同（两者都必须实现；SQLite migration import 不在此列）：
  read_staged_snapshot(staging_id, *, source_id) -> SessionSnapshot
    读 staging 中复制自源的 A/B/D；File=session.json，SQLite=DB 行；
    不写盘，不暴露物理 schema。
  rewrite_staged_session(staging_id, *, target_id,
                         snapshot: SessionSnapshotWrite,
                         event_transform: EventTransform | None = None,
                         append_events: Sequence[EventWrite] = ()) -> None
    staging 目标改为 target_id；A/B/D 整行替换；事件只做定向 transform；
    File 未命中行保持原始字节；SQLite 单事务；失败回滚，staging 不半写。
  finalize_cloned_session(staging_id, target_id) -> None
    既有原子发布；校验 schema/FK/meta cache 后 rename；失败不覆盖目标。
  EventTransform：
    kinds: tuple[str, ...]（空=全部事件）
    rewrite(kind, payload) -> dict | None
    （None=保持原事件；返回 dict=替换 payload）
    回调是纯语义；平台负责解码/编码、行字节保留、事务/回滚。
  EventWrite：
    与当前事件 schema 同形（seq/event_id/kind/payload/ts）；
    append_events 只允许追加到 staging 末尾，seq/event_id 由平台校验。
```

约束：

```text
File 与 SQLite fork 必须共用同一 typed mutation/finalize 合同与合同测试；
不得在 product 里维护第二套 SQLite/File 写入。
product 保留 fork 语义（branch plan/cut boundary/fork meta/children/remap/
attachment rebase/runtime rebind）；平台只提供存储 mutation/finalize 原语。
现有 clone_session_storage(source_id, target_id, through_seq=) 仍是 staging
构建入口；typed mutation 在其后写 A/B/D/事件。
```

### 6. SQLite migration/import API（仅 SQLite）

```text
SqliteSessionStore（或 SessionStore 可选 capability；File 明确不支持并
fail-visible）：
  create_import_staging(staging_id) -> None
    建当前 schema/索引/视图/user_version 的隐藏 staging；空 A/B/D/C。
  write_import_snapshot(staging_id, snapshot: SessionSnapshotWrite) -> None
  append_import_events(staging_id, events: Iterable[EventWrite])
    -> ImportStats
    保留 event_id/seq/ts/kind/payload/turn_id；seq 必须递增/唯一；
    torn tail/gap 由产品报告，平台不猜默认值。
  validate_import_staging(staging_id, *, target_id)
    -> SessionStorageInspection
    校验 schema/user_version/index/view/FK/WAL/meta cache；失败 fail-visible。
  finalize_import(staging_id, target_id) -> None
    WAL checkpoint + A cache 派生 + 原子 rename；不覆盖既有目标。
```

约束：

```text
0.50.10 File -> 新 SQLite 的旧格式解析/字段映射/迁移报告/备份/CLI 留在 product
（产品版本化职责）；新格式目标写入/校验/finalize 只经上述 import API。
FileSessionStore 不实现 migration import；不是“File 也必须同语义”。File 的
普通 fork 仍由第 5 节 typed fork 合同覆盖。
产品迁移工具对旧 File 的 session.json/events.jsonl 只读解析合法；不得直接写
新格式 session.db/session.meta.json/平台 File staging。
```

### 7. 公开错误/诊断/租约/成本类型

```text
公开类型（OUT-000732 登记/导出；不得只用实现内部名）：
  租约：SessionBusy / SessionLeaseLost / SessionLeaseError / lease_is_held
  存储诊断/错误：SessionScanResult / SessionScanSkip / CloneStorageResult /
    SessionIndexUnsupported / SessionCloneError / EventLogCorrupt /
    EventNotFoundError
  成本投影：rebuild_cost_data（事件→cost_data，schema=2；fork prefix 显式
    preserve_cache_on_empty=False, include_keepalive=False）
```

### 8. 守卫分层（hard + soft/ratchet）

```text
Hard（立即 fail）：
  1) 平台 import product / 平台出现 .deeparche 字面量（既有）；
  2) product import sqlite3 / 直接 sqlite3.connect / PRAGMA / session.db /
     物理表 SQL / 平台 File staging 直写（旧 0.50.10 File 只读解析除外）；
  3) product→platform 模块 allowlist 保留；正则覆盖 protocols 与顶层
     deeparche；未授权模块 fail；
  4) product 新引入平台 `_` 私有符号 fail（历史 3 个私有符号在 P1 清理前
     grandfather，清理完成即硬禁）；
  5) purity_whitelist 保持空。

Soft/Ratchet（渐进收敛，不阻断既有合法实践）：
  - 253 个既有 product→platform 导入符号/151 个未登记符号做 inventory/分类；
    通用稳定分批登记公开契约，产品专属/内部逐项清理；
  - 不一次性建 253 符号全局白名单；按模块“符号契约锁”推进：已锁模块的
    product import 必须命中公开符号集；未锁模块仍按模块 allowlist + 私有符号
    禁令；
  - 新增未登记平台符号才阻断；新增公开 API 必须同步符号契约/CONTRACT；
  - 负向测试覆盖平台反向依赖、product 直接 SQLite/PRAGMA、未授权 protocols、
    新私有符号；正向测试覆盖合法 product DTO/门面/factory 二次封装。
```

### 9. 落地拆分（OUT-000732..735）

```text
OUT-000732 Phase 1：实现第 3/4/5/6/7 节公开 API；File+SQLite 合同/回滚/
  性能等价比；SQLite import 仅 SQLite；不暴露原始 SQL/schema。
OUT-000733 Phase 2：session_storage.py（当时名为 session_migration.py）
  删除 sqlite3/PRAGMA/私有常量/
  _session_identity_from_index/_session_fork_from_index/_safe_id；目标新格式
  写入经第 3/6 节 API；保留旧 File 只读解析/报告/备份/CLI。
OUT-000734 Phase 3：session_branch.py 删除 sqlite3/DB_SCHEMA_VERSION/直接
  session.db/PRAGMA/SQL/_read_staged_durable/_rewrite_staged_*；改用第 4/5
  节 API；修正 protocols 正则；加 hard/soft 守卫与负向/正向测试。
OUT-000735 Phase 4：硬化/closeout；核对 product 无物理存储直写与新私有符号；
  更新符号 inventory；L1/L2/L3 与 96e/2.4GB 等价/性能验收。
```

## Phase 1 公共存储 API 实现补充（追加：OUT-000732——2026-12-16）

> 本节只追加实现口径与 OUT-000733/734 约束，不删除、不改写上文。实现位置：
> `deeparche.orch.session`（DTO/派生/File）与 `deeparche.orch.sqlite_session`
> （SQLite）；`deeparche.orch` 顶层重新导出下列公开符号。产品仍须在
> OUT-000733/734 完成调用方切换，本节实现不切换产品调用方。

### 1. 已实现的公开符号

```text
派生/安全 id：
  SessionIdentity / SessionFork / derive_session_identity /
  derive_session_fork / validate_session_id / new_session_id
A/B/D DTO：
  SessionMetaWrite / SessionStateWrite / SessionDerivedWrite /
  SessionSnapshot / SessionSnapshotWrite（别名）/ UNSET
staged mutation：
  EventWrite / EventTransform / ImportStats / read_staged_snapshot /
  rewrite_staged_session
存储检查：
  SessionLayout / SessionStorageInspection / session_layout /
  inspect_session_storage / validate_session_storage / repair_meta_cache /
  write_session_snapshot / update_session_meta
SQLite migration import（File 明确不支持）：
  create_import_staging / write_import_snapshot / append_import_events /
  validate_import_staging / finalize_import
错误/诊断/成本：
  SessionIndexUnsupported / SessionCloneError / SessionScanResult /
  SessionScanSkip / CloneStorageResult / EventLogCorrupt /
  EventNotFoundError / SessionBusy / SessionLeaseLost / SessionLeaseError /
  lease_is_held / rebuild_cost_data
```

实现细节：

```text
File 后端：
  - session.json 仍是 A/B/D 物理索引；身份/fork 字段由 checkpoint/fork 派生。
    write_session_snapshot/rewrite_staged_session 要求 SessionMetaWrite 的
    identity/fork 字段与派生值一致，否则 ValueError（不存第二份身份真源）。
  - repair_meta_cache 无独立 cache，no-op 返回 False。
  - inspect meta_cache 由 session.json 的 format/count_is_estimate/session_id
    状态给出；validate_session_storage 同时解析 events.jsonl（坏行
    EventLogCorrupt）。
SQLite 后端：
  - session_meta 是 A 权威；typed 写入整行保存 identity/role/last_active 等，
    不重新由 checkpoint 推导（导入/迁移可保留历史字段）。
  - write_session_snapshot/update_session_meta 单事务 + 提交后刷新
    session.meta.json；失败回滚。
  - inspect 只读 PRAGMA user_version/meta cache/WAL 状态；validate 校验对象/
    索引/foreign_key_check；正常活跃会话的 wal_pending 只报告，不视为错误。
  - repair_meta_cache 由 DB session_meta 重写 A cache；cache 已一致返回 False。
save_index（两后端）：
  - 增加可选 role/last_active（role=None 保留旧角色、新建默认 default；
    last_active=None 当前时间），既有调用语义不变。
```

### 2. staged fork mutation 语义（两后端）

```text
read_staged_snapshot(staging_id, source_id)：
  - File：有 session.json 则读 A/B/D（身份/fork 由派生补齐）；prefix staging
    无索引时返回消息数 0 / estimate=True 的默认快照。
  - SQLite：按 source_id 读 staging 行（head clone 复制源行；prefix staging
    无行时返回同样默认快照）。
rewrite_staged_session(staging_id, target_id, snapshot, transform, append)：
  - snapshot.meta.session_id 必须为空或等于 target_id；staging 行/索引写
    target_id，finalize 只做原子发布。
  - 缺 created_at/last_active 时用当前时间；message_count 下限 0。
  - EventTransform.prefilter_tokens 是廉价子串预筛：File 输入原始事件行文本，
    SQLite 输入 payload_json 文本；不含 token 的事件保证原字节/raw payload
    不变。kinds 为空表示全部 kind。
  - rewrite 返回 None 或 payload 未变化 ⇒ 保留原始行/payload；返回 dict ⇒
    仅替换 payload；File 未命中行逐字节保持，SQLite 仅 UPDATE 命中行。
  - append_events 仅允许 seq > 当前 max 且 event_id 唯一（严格递增）；校验在
    写入前完成，失败不产生半批。
  - File 事件文件/索引任一写失败都尝试恢复原字节；SQLite 单事务回滚。
finalize_cloned_session：
  - 既有原子发布语义不变；staging 的 A 行/session.json 已为 target_id。
```

### 3. SQLite migration/import 语义（File 不支持）

```text
staging_id 与目标 session_id 解耦：
  - create_import_staging(staging_id) 只决定隐藏 staging 目录；
    write_import_snapshot 的 snapshot.meta.session_id 才是目标 A 行 id；
    validate/finalize 的 target_id 必须与该行一致。
  - 迁移工具应使用与 target 不同的隐藏 staging id；不得把 staging 目录当作
    目标会话直接暴露。
写入/校验：
  - write_import_snapshot 写 A/B/D 并刷新 staging meta cache；只允许一个
    session_meta 行。
  - append_import_events 保留 event_id/seq/ts/kind/payload 并重算 turn_id；
    seq 严格递增/event_id 唯一；gap 由产品报告，平台不补默认值；
    ImportStats=(events_written, min_seq, max_seq, last_event_id) 为累计值。
  - validate_import_staging 校验 schema/user_version/对象/索引/FK/单一行/
    target 行/meta cache/WAL；WAL 残留 fail-visible。
  - finalize_import 先 checkpoint/派生 A cache，再发布：
      目标目录不存在 ⇒ 原子 rename；
      目标目录存在但无 session.db/session.meta.json（如原地迁移的旧 File
      目录）⇒ 逐条目原子搬入、冲突前置拒绝、失败回滚；既有旧文件不动，
      由产品迁移工具负责备份/清理策略。
    FileSessionStore 五个 import 方法一律 SessionIndexUnsupported。
```

### 4. 与 Phase 2/3 的边界

```text
OUT-000733（迁移）：
  - 删除 sqlite3/PRAGMA/DB_FILENAME/META_* /_safe_id/_session_*_from_index；
    旧 File 只读解析/字段映射/报告/备份/CLI 保留在 product。
  - 目标写入只走 create_import_staging/write_import_snapshot/
    append_import_events/validate_import_staging/finalize_import；
    附件/.state 等 E 类暂存路径只经 session_layout(staging).attachments_dir
    等安全路径，不写物理表。
OUT-000734（fork）：
  - 删除 _read_staged_durable/_rewrite_staged_* 与直接 session.db/PRAGMA/SQL；
    fork 语义（cut boundary/children/remap/epoch/cost/attachment rebase/
    runtime rebind）仍由产品决定。
  - 新流程：clone_session_storage → read_staged_snapshot →
    rewrite_staged_session（EventTransform 做 task ref remap；空前缀
    append_events 写 epoch）→ finalize_cloned_session。
    transform 可用 prefilter_tokens=("session=",) 保持 2.4GB 窄扫描等价。
本阶段不切换产品调用方；产品仍通过旧私有名调用，故私有 wrappers 仅作内部
过渡，不属于公开符号，OUT-000733/734 完成后禁止新引用。
```

### 5. 验证口径

```text
共享合同测试（code/deeparche/tests/test_session_store_contract.py）新增：
  公开派生/安全 id、layout/inspect/validate/repair、typed snapshot/局部 meta、
  staged rewrite（raw 保持/append/空前缀/失败回滚/源不变）、SQLite import
  （批次/WAL/FK/meta cache/finalize/原地合并/冲突）、公开错误/租约/成本、
  公开 API 无 sqlite3/PRAGMA/物理表/SQL 签名暴露。File/SQLite 同组用例；
  import API 仅 SQLite。L1/L2/L3 证据见 REPORT-000779。
```

## Phase 4 硬化与 closeout 补充（追加：OUT-000735——2026-12-16）

> 本节只追加 Phase 2/3 落地后的两处契约收敛与收尾口径，不删除、不改写上文。

### 1. `rewrite_staged_session` 的空 `session_id`

```text
上文 §2 已规定 snapshot.meta.session_id 允许“为空或等于 target_id”。
Phase 4 修正实现与契约对齐：
  - `_require_session_snapshot` 只要求 session_id 是字符串（允许 ""）；
  - `rewrite_staged_session` 遇到 "" 时绑定 target_id（写 staging 行/索引）；
  - `write_session_snapshot` 仍要求 snapshot.session_id == 显式 session_id；
  - `write_import_snapshot` 仍要求 snapshot.session_id 是显式目标 id
    （空串由 validate_session_id 拒绝）。
共享合同测试覆盖空串绑定（File + SQLite）。
```

### 2. SQLite import 的 `message_count=-1`（计数未知哨兵）

```text
events-only 迁移契约（name=""、message_count=-1、count_is_estimate=true）
此前由产品在 finalize 后二次调用 update_session_meta 恢复，存在
“已发布但恢复失败”的窄窗口。Phase 4 收敛为平台 import 直接写：
  - `write_import_snapshot`（仅 SqliteSessionStore）允许 message_count=-1；
    小于 -1 的负数 fail-visible（ValueError）；
  - staging A 行/cache/finalize 全链保留 -1；read_staged_snapshot 原值返回；
  - `write_session_snapshot`/`rewrite_staged_session` 的 message_count
    下限仍为 0（fork/普通写入不携带未知哨兵）；
  - 产品迁移工具不再在 finalize 后二次写入 message_count（窗口消除）。
共享合同测试覆盖 import -1 直写与 < -1 拒绝；迁移测试以 spy 断言
write_import_snapshot 收到 -1 且 update_session_meta 调用为 0。
```

### 3. 守卫与 inventory 最终状态（Phase 4）

```text
hard（fail）：平台反向 import product/.deeparche；product 直接 sqlite3/
  PRAGMA/会话表 SQL/新格式 File staging 直写；未授权平台模块/顶层符号/
  平台 `_` 私有符号；锁定公开存储模块的符号契约外导入；purity_whitelist 非空。
soft/ratchet：其余历史 product→platform 导入只输出 inventory/分类，不建
  253 符号全量硬白名单。Phase 4 实测：product files=166、unique pairs=253、
  platform modules=65、private symbols=0；分类 builtin=30/core=102/llm=17/
  orch=77/protocol=4/storage-contract=23。收敛计划：新增符号才阻断；锁定
  模块按需扩公开符号集并同步本节/CONTRACT。
旧 0.50.10 File 只读解析（product/migrations/session_storage.py）豁免；产品二次封装/DTO/
  门面/factory 合法，不视为第二实现。
```

## 计时与内部操作通知契约（追加：PLAN-000454 T0 / OUT-000736——2026-12-16）

> 本节是追加契约章节，不删除、不改写上文任何既有契约；与「平台·core / llm /
> orch / builtin」「会话存储端口与字段权威」「底座内部分层」章节并用。
> 依据：PLAN-000454、DEC-000142 D1-D5、REPORT-000783/000784/000793。
> T0 只冻结字段/状态/时钟/单一来源与展示语义，不改行为代码；
> T1/T2/T3/T4/T5/T6 按本节接线；发现冲突时停止并回到本节。

### 1. Timing 单一来源与字段权威（D2）

```text
顶层 sys_turn_meta（现有事件，不新增事件类型）继续 canonical：
  sys_turn_meta.duration_ms = run_turn wall（time.monotonic()；含模型/工具/
    审批/压缩等待，不含入队等待；TG1 语义不变）；
  sys_turn_meta.generation_ms = assistant usage.elapsed * 1000（生成耗时；
    仅已知时写，0 = 未记录，不猜测；TG1 语义不变）；
  completed_at/stopped/ui_ts 等既有字段不变。

timing（可选对象，随 assistant target 的同一条 sys_turn_meta 落盘）只新增：
  queue_wait_ms / tool_total_ms / approval_wait_ms / compaction_ms / steps[]
禁止：
  不新增 timing.total_ms；
  不新增 timing.generation_ms；
  不新增任何同义 total/generation 副本或第二事件/第二 DB；
  timing 不得进入模型消息字节（build_messages 不读取）。
缺失 = unknown：字段不存在表示未记录，不得补 0、不得从 wall 推算；
0 只表示边界真实测得 0（例如无审批且已知）。
时长单位 ms（int(round(...))）；duration 只用单调时钟测量；
wall/ISO 时间只做绝对时间戳，不参与 duration 计算。
一个 turn 只写一条聚合 timing，不逐阶段 fsync。
sys_tool_timing 仍是工具**实际执行**耗时的唯一 canonical；
tool_total_ms 只是 turn 级聚合，不替代/不复制工具事件。
各 phase 是描述性分解，不保证互斥；读取方不得用子阶段之和对账/替代 duration_ms。
queue_wait_ms 是 turn wall 之外的前序阶段，不得加进 duration_ms，也不得从
duration_ms 反推。
```

### 2. steps[] 只承载 timing（D3）

```text
steps[] 是 timing 内的 step 级 timing 列表，只含：
  step_index      int，与 step_usages 下标 / step_ready.extra.step_index 同值；
  generation_ms   int，本 step 模型生成耗时（未知则省略）；
  tool_ms         int，本 step 工具执行耗时（未知则省略）。
禁止复制：
  step_id / assistant_event_id / turn_id / usage / tokens / cost / pricing /
  model / role 等身份或 usage 字段；
  step 身份/usage 的唯一来源继续是 step_usages（assistant 事件）与
  step_ready（G1-G3 公共通知）；
  不得另建第二套 step 记录/事件。
steps[] 只对已有 timing 事实的 step 生成；缺失/空列表 = unknown，
不得伪造占位 step，不得把 0 当未知。
```

### 3. queue_wait 单调时钟（D5 / T4）

```text
InputQueue._Item 增加 enqueued_mono = time.monotonic()（入队时刻）；
保留 enqueued_at（wall，供展示/审计），不得用 enqueued_at 计算时长。
claim（claim_head/process_next 等价消费点）后：
  queue_wait_ms = int(round((time.monotonic() - enqueued_mono) * 1000))
业务条目 user_text/command 都计算；confirm/cancel 控制消息不走业务队列，不计算。
queue_wait 由产品计算，经 orch 公开 turn 参数传入；core/loop 不反向依赖 InputQueue。
跨进程/恢复/会话切换/缺失 enqueued_mono => unknown；
不得回退 wall 时钟、不得估计。
```

### 4. 自动压缩 actual attempt 生命周期（D1/D4）

```text
通道与权限：
  sys_internal（role=internal，用户可见、模型不可见、durable，critical=True）；
  kind=compaction；不得使用 system_notice；
  不得等待 turn_boundary 队列（start/end 在产生点立即 append 并即时展示）；
  不得进入模型消息字节。

事件形状（start 与 end 同一 operation_id）：
  kind           = "compaction"
  operation_id   会话内唯一，start/end 严格配对
  phase          = "start" | "end"
  source         = "auto"（手动压缩后续单独定义 source，不复用 auto）
  status         start="running"；end ∈ "succeeded"|"failed"|"cancelled"|"interrupted"
  started_at     ISO8601 UTC（Z）；end 可含 finished_at
  duration_ms    end 可选，int；实际测量，不估算
  index/max_tokens/api_input   start 上下文（来自真实压缩尝试）
  before_tokens/after_tokens   可选；只写真实已知值，未知省略
  tail_count / summary_event_id
                 end 可选；summary_event_id 只引用 durable sys_compaction，
                 不复制摘要正文
  stage          end 失败时 ∈ "summary"|"apply"|"persist"|"projection"
  error_code     稳定错误码（如 summary_timeout/summary_error/apply_error/
                 persist_error/projection_error）；不得只写自由文本
  context_changed
                 仅 end：true 当且仅当 durable sys_compaction 已写入
                 （上下文窗口已改变）；摘要失败/写入失败=false；
                 durable 已写但 evict/projection 失败=true
  text           产品文案（用户可见）；不是事实来源

start 只在实际尝试：
  policy 完成 hard/force/经济性/结构性判定并真正进入摘要前才发 start；
  未越 hard、soft 仅提示、防抖/卡住、below_economy、nothing_older、
  nothing_foldable、no_turns 等结构跳过 => 无 start、无 end。
check 脉冲：
  loop 现有 StreamEvent(type="compaction", delta="start"|"end") 是压缩检查脉冲，
  不是 actual start；不得显示为用户“压缩开始”，不得映射为 sys_internal
  start/end，不得作为 durable 事实。
actual attempt 才发 sys_internal start/end；展示层按 operation_id 去重，
同一操作只播报一个用户可见生命周期。

最终化归 Loop（D1）：
  policy 负责实际摘要的 start 事实与 summary 结果（operation_id/start 元数据）；
  Loop 在 maybe_compact 返回后执行 context.apply_compaction，
  并在 sys_compaction durable + evict + projection **全部结束**后 finalize end；
  succeeded 仅当 summary/apply/persist/projection 全部成功；
  summary 成功但 apply/persist/projection 失败 => end failed + 真实 stage，
  不得提前 success；
  cancel/异常/中断进入 end cancelled/failed，不得悬挂；
  observer/通知回调异常必须隔离，不得改变压缩本体 fail-closed 结果、不得吞掉 end。

读取/恢复：
  重放按 operation_id 配对；start 无 end => interrupted/unknown，不伪造成功；
  重复 start/end 不重写 durable 事件，展示层去重；
  缺少生命周期字段 => unknown，不推断成功；0 兼容：不迁移、不补写历史。
```

### 5. 禁止与接线

```text
禁止：
  新增事件类型（复用 sys_turn_meta + sys_internal）；
  第二队列/第二事件库/第二 timing 服务/第二通知总线；
  core import product；产品直接写平台物理存储；
  把 timing/生命周期写入模型消息；
  check 脉冲冒充 actual start；失败显示为成功。
接线（后续任务）：
  T1 core step/approval timing -> T3 orch TurnTiming；
  T2 compaction actual attempt observer + Loop finalize -> T5 sys_internal；
  T4 InputQueue enqueued_mono -> T3 queue_wait；
  T6 display/transcript/recovery 只读同一投影。
契约测试：tests/test_timing_notification_contract.py（T0）。
```

## 会话写栅栏与后台操作 token 契约（追加：PLAN-000455 T0 / OUT-000744——2026-12-17）

> 本节是追加契约章节，不删除、不改写上文任何既有契约；与「平台·core / llm /
> orch / builtin」「会话存储端口与字段权威」「底座内部分层」章节并用。
> 依据：PLAN-000455、REPORT-000794/000795/000796、PROP-000106、
> REPORT-000803（D1-D3 已由用户认可）。
> T0 只冻结字段/生命周期/错误/接线点，不改行为代码；T1/T2/T3 按本节实现；
> 发现冲突时停止并回到本节。

### 1. 所有权与不新增原语

```text
SessionWriteFence、session_generation、BackgroundOperationToken 是
ContextManager（会话级 Context 所有权）的运行时生命周期属性，
不是第四原语、不是新服务、不是新事件源、不是新状态库。

- 归属：core.context.ContextManager；由 Context/EventLog 的既有写入边界承载。
- 不持久化：generation/fence/token 不进入 EventLog、session.json、索引、
  Telemetry、UI 或模型消息字节。
- 不跨进程/跨恢复：resume/from_events/from_window 得到的新 Context 从
  generation=0 开始；不推断、不迁移、不补写历史。
- 不替代既有 SessionLease（跨进程 writable owner）：SessionLeaseLost/
  writer_epoch 语义保持；本栅栏只约束进程内会话结构操作与后台派生写入的
  生命周期，两者可同时生效。
- 不把“所有后台任务串行化”：多个 BackgroundOperationToken 可并存；
  只有结构操作 fence 是互斥的，且只作用于 token 生命周期，不阻塞主
  user/assistant/tool/turn 内容写入。
```

### 2. session_generation 与 SessionWriteFence

```text
ContextManager.session_generation: int
  - 新 Context（新建/resume/from_events/from_window）从 0 开始；
  - 单调递增，只在 begin_session_mutation() 成功时 +1；
  - 普通事件 append、内容写入、view_epoch/seq、lease writer_epoch 均不改变它；
  - 不因 abort/异常回退；generation 永不复用（防 ABA）。

ContextManager.begin_session_mutation(owner: str) -> SessionWriteFence
  - owner 是稳定归属字符串（如 "session_branch.fork" /
    "session_branch.revert" / "session_branch.undo"），core 不解释业务名单；
  - 同一 Context 同时最多一个 active fence；已有 active fence =>
    raise SessionMutationBusy（不排队、不等待、不自动重试）；
  - 成功：generation += 1，登记 active fence，返回 SessionWriteFence；
  - generation 推进与事件 append/token 校验共用同一序列化域
    （TimelineWriter 锁），禁止“先检查再 append”的两段式；
  - begin 不阻塞主内容写入；它只使旧 token 失效、阻止新 token 取得。

SessionWriteFence（frozen dataclass）
  fence_id      会话内唯一（运行时）
  owner         发起结构操作的产品归属字符串
  generation    begin 后的 generation
  context_id    签发 Context 的实例身份（运行时）
  release()     释放 active fence；同一 fence 幂等；释放不改变 generation。
                释放外部/未知 fence => SessionMutationError（fail-visible）。

同一会话中结构性 Context 替换（revert/undo 的 from_branch）：
  新 Context 必须以旧 Context 的 generation（fence 已推进后的值）作为初始
  generation，不得更低；旧 token 仍因 context_id 不同而无效。
  fork 产生的新会话是新 Context，generation 从 0 开始。
```

### 3. BackgroundOperationToken

```text
ContextManager.acquire_background_token(owner: str) -> BackgroundOperationToken
  - 仅用于生命周期可能超出当前前台回合的异步派生操作（auto-title 等）；
    同步回合内 sidecall 不取得 token；
  - active fence 存在 => raise SessionMutationBusy（不等待）；
  - 不因取得 token 而阻塞其它 token 或主回合；
  - 不持久化、不跨 Context/会话/进程复用。

BackgroundOperationToken（frozen dataclass）
  operation_id  会话内唯一（如 "bg-<hex>"）
  owner         归属字符串（如 "model_calls.title"）
  context_id    签发 Context 的实例身份
  generation    取得时的 session_generation

有效性：
  ContextManager.validate_background_token(token) -> bool
  valid iff token.context_id == 当前 Context 实例 identity
       且 token.generation == 当前 session_generation。
  fence begin 使 generation +1 => 所有已取得 token 立即且永久失效；
  普通内容 append 不使 token 失效；
  过期 token 不得“刷新/续期/重试”；如需继续，产品按自身策略重新取得
  （title 按 D2 不重试）。
```

### 4. fenced background append 与错误

```text
以下入口增加 keyword-only background_token: BackgroundOperationToken | None = None：
  ContextManager.append_control
  ContextManager.append_request_intent
  ContextManager.append_model_result
（T1 实现；主循环/用户/assistant/tool 路径不传 token，语义不变。）

background_token 存在时：
  - 在 TimelineWriter 同一锁内校验 context_id/generation，再 append；
  - token 无效/已过期/外部 Context =>
    raise SessionWriteFenced（不写事件、不写 journal、不推进 seq）；
  - token 有效 => 正常 append；事件按原 critical/durable 语义落盘；
    core 在事件 payload 顶层写入 background_sidecall=true 与
    background_owner=token.owner（调用方不得自行伪造标记）；
  - token 本身与 generation 不写入事件（不成为第二权威）。
background_token 不存在：当前前台写入语义不变，不自动推断 background。

错误（core 定义并公开；不得复用 orch.SessionLeaseLost）：
  SessionMutationError(RuntimeError)      栅栏协议错误基类
  SessionMutationBusy(SessionMutationError)
      begin 时已有 active fence / fence 期间取得 token；
  SessionWriteFenced(SessionMutationError)
      token 过期/外部 Context/不得写入；携带 operation_id/owner/reason/
      expected_generation/current_generation。

调用方策略：
  - core 不静默丢弃：总是抛类型化错误，由产品决定丢弃/失败呈现；
  - title：捕获 SessionWriteFenced/SessionMutationBusy，按 D2 丢弃；
  - 其它后台操作：必须明确处理（丢弃/返回 fallback/可见告警），
    不得吞掉后继续写第二路径；
  - SessionLeaseLost 仍由 journal 抛出，与本错误独立；不得互相替代/吞并。
```

### 5. 事件标记

```text
background_sidecall: true
background_owner: "<owner>"
  - 仅由带有效 token 的 append 写入；顶层字段；
  - sys_request（sidecall）：标记存在；主循环 sys_request 不标记；
  - sys_model_result（sidecall）：标记存在；
  - sys_internal kind=title：与现有 kind/title/text 并存，标记存在；
  - 标记只做归属/诊断/投影，不作为 stale 放宽的唯一依据；
    fork/revert 的 freshness 仍由 plan/generation/fence/seq 判定，
    不得仅凭标记忽略事件；
  - 仅字面 true + 非空 owner 表示 background；缺失/false/未知值按前台
    事件处理，不迁移、不推断；
  - 标记不得进入模型消息字节，不改变 title 用户可见/模型不可见语义。
```

### 6. D1：fence 覆盖与 plan reservation

```text
SessionBranchService 的以下操作取得同一个 session mutation fence：
  fork：plan_fork / plan_fork_event / plan_fork_head -> commit_fork
        短 fence：plan 前取得，commit 结束（成功/失败）释放；
  revert：plan_revert / plan_revert_event / plan_revert_turn /
          plan_revert_checkpoint -> commit_revert
        reservation 从 plan 持有到 commit 或 abort；用户确认/API 分离期间
        持续有效；
  undo：undo_revert 全程持有；空栈 no-op（performed=False）不取得 fence。

plan 规则：
  BranchPlan 增加 fence_id / expected_generation（T3 接线）；
  plan 返回前已在 fence 内推进 generation；
  commit 必须校验 plan.fence_id 仍是当前 active fence 且
  expected_generation == 当前 generation；否则
  raise BranchPlanFenceLost(BranchPlanStale)（无 mutation、fail-visible）；
  没有 reservation 的 plan（旧 plan/被 abort/外部 plan）一律不可 commit，
  不做兼容推断；
  abort_branch_plan(plan) 释放 reservation；同一 plan 重复 abort 幂等；
  任何 plan 之后未 commit 的路径（预览取消/确认拒绝/异常/API 丢弃）
  必须 abort；产品接线点见第 10 节。

stale 语义不变：
  - fence 不隐藏主内容变化；fork/revert 仍执行 _check_plan_fresh，
    真实 user/assistant/tool/turn/compaction/branch/reset 变化仍
    BranchPlanStale；
  - fork 仍按 plan boundary clone（head 用 through_seq=expected_max_seq；
    event 只用目标前缀），不复制 fence 后事件；
  - 第二个结构操作遇 active fence => SessionMutationBusy，不排队；
  - fence 释放后新 token 可取得；abort 不回退 generation（旧 token 仍失效）。
```

### 7. D2：title 被 fence 后丢弃

```text
maybe_schedule_title：
  - should_attempt 通过后先置 title_attempted=True，再取得 token；
  - 取得 token 失败（active fence/其它）=> 不启动后台线程，title 丢弃；
  - title_attempted 保持 true，不自动重试、不清除、不另排队；
  - 用户仍可 /name；手动名优先级不变。

title 后台线程：
  - sys_request/sys_model_result/sys_internal 均携带 token；
  - 任一步 SessionWriteFenced =>
    丢弃 title：不再 set_name、不再 append、不 queue、不重试；
  - 主回合不受影响；title 仍用户可见、模型不可见；
  - 不新增第二 title 队列/第二事件源/跨会话写入；
  - 不隐式承诺“下一安全点重排”；若未来需要重排，另立设计。
```

### 8. D3：set_name 前 token 校验

```text
_generate_title_bg 在 session_mgr.set_name(...) 之前必须调用
validate_background_token(token)；无效 =>
  不 set_name、不 append sys_internal、不 queue title。

说明：set_name 是会话存储副作用，不只是事件保护；仅保护 append
不足以避免“事件被丢弃但名字已改”的半状态。

边界（如实冻结）：
  set_name（SessionStore）与 sys_internal append（EventLog）不是同一事务。
  pre-check 通过后、append 前仍可能发生 fence；此时：
    - 事件被 SessionWriteFenced 拒绝（不进入 EventLog）；
    - 名字可能已写（best-effort 元数据）；
    - 不重试、不回滚名称、不 queue；
    - EventLog 单一真源与 fork 快照不被破坏。
  若未来要求名称与事件严格原子，另立产品侧协议；本计划不引入跨存储事务。
```

### 9. 0 兼容 / legacy unknown

```text
- 当前只有当前 schema：generation/fence/token 不落盘，无旧字段、无 alias、
  无双读、无 fallback、无默认值、无迁移器；
- 缺 background 标记的事件 = 当前前台事件，不是“旧版本”；
  缺失/false/未知标记不推断为 background；
- 缺 fence_id/expected_generation 的 BranchPlan 不可 commit，
  fail-visible 重新 plan，不做兼容；
- resume/恢复/新进程：generation=0、无 token、无 fence；后台操作不复活；
- 事件中的标记只做归属/诊断，重放/恢复不据此重建 token/fence/generation；
- 旧会话/旧索引/旧 branch 输入不读取、不迁移、不告警。
```

### 10. 接线点（T1/T2/T3）

```text
T1 core Context：
  core/context.py：TimelineWriter（序列化域）、ContextManager、
    append_control / append_request_intent / append_model_result、
    from_branch（generation 延续）；
  core/__init__.py 与顶层 deeparche/__init__.py：导出新类型/错误；
  tests/contracts_snapshot.json：签名变化由
    scripts/gen_contracts_snapshot.py --update 同步；
  CONTRACT 本节由 T0 完成。

T2 product title/sidecall：
  product/orch/model_calls/service.py：sys_request / sys_model_result；
  product/orch/auto_title.py：maybe_schedule_title / title_attempted /
    _generate_title_bg / set_name / sys_internal title；
  product/orch/assembly.py：event_context；
  sidecall 必须使用取得 token 时的同一 Context；跨 Context 写入按
  foreign_context 拒绝，禁止 title 写入 fork 后的新会话。

T3 product branch：
  product/orch/session_branch.py：plan_fork / _check_plan_fresh /
    commit_fork / _commit_fork_head / plan_revert / commit_revert /
    undo_revert / _swap_context / _install_forked_context、
    abort_branch_plan；
  product/api/runtime.py：fork_session / revert_plan / _branch_plans /
    revert_commit / revert_undo 的 abort 收口；
  product/orch/actions/session.py：fork 的 plan→commit abort 收口；
  product/orch/actions/revert.py：plan/commit/undo 的 abort 收口。
```

### 11. 禁止与验收

```text
禁止：
  新增第四原语/第二事件库/第二状态库/Telemetry DB；
  把 title 名称/业务策略/固定命令名单放入 core；
  用 sleep/join/重试掩盖竞争作为修复；
  把“所有后台任务串行化”或全局长锁写入实现；
  用 background 标记单独放宽 BranchPlanStale；
  把 generation/token 写入事件作为第二权威；
  扩大到 UI/命令并发/压缩算法；
  修改真实 96e 会话；push/发布。

验收（T1/T2/T3 及 T5）：
  - 旧 token 在任何 fence 之后都不能写入；
  - title 在 fork/revert/undo plan→commit 任意时点完成都不导致 stale；
  - 内容/结构 append 仍 BranchPlanStale；
  - title 被 fence 后不写旧 timeline、不 set_name（pre-check 后）、不 queue；
  - 主回合 sys_request 无 background 标记；
  - fork 分支前缀不含 fence 后事件；
  - 确定性竞态测试，不依赖 sleep/join；
  - L1 计数随新增测试更新，不删/跳过/弱化断言。
```

契约测试：tests/test_write_fence_contract.py（T0）。

---

## 分页契约 v2（DEC-000147 / PLAN-000476 / PROP-000118）

> 状态：frozen（2026-12-21；P0-P4）
> 取代（supersede）：DEC-000143 D4 / DEC-000146 的 8 MiB 页预算；上方
>       「展示记录有界投影（OUT-000719）」的 16KiB 截断契约早已退役。
> 适用：entity / event / interaction 三族页面；非分页集合用 view。
> 不适用：event.detail / EventLog/schema/seq / 模型上下文 compaction；
>       响应字节/流/压缩属于 transport；WebUI 属于项目外，不修改、不兼容、不测试。

### 1. 页面族与最小颗粒

| 页面族 | 典型端点 | items 颗粒 | 分页依据 | 页预算 |
|---|---|---|---|---|
| EntityPage | workspace.list / session.list / queue / approval / backup / cost.turns / cost.steps / event.targets | 实体行 | 稳定 keyset | limit = 实体行数 |
| EventPage | event.since / event.stream | 原始事件 EventEnvelope | seq | limit = 原始事件数 |
| InteractionPage | event.history / session.show / snapshot transcript | InteractionUnit | unit 边界 start_seq/end_seq | limit = InteractionUnit 数 |

```text
MetadataView 不是 Page：state.list 等小集合没有 cursor/limit；
不套 PageResult，也不伪造 has_more。
```

### 2. InteractionUnit（user-anchored）

```text
InteractionUnit =
  一条可见 user turn
  + 其后到下一 user turn 或 reset/revert/branch 可见性边界之前的全部可见记录。

合法形态：user + assistant + tool...；user-only；user + partial assistant；
control-only（整段无 user 的会话）。

不变量：
  - 不拆 tool_call/tool_result；
  - 不拆 control/notice/compaction；
  - 不跨 reset/revert/branch；
  - “问答对”不是不变量；InteractionUnit 才是。
```

### 3. 统一返回形状

```text
PageResult(items: tuple[T, ...], page: M)
PageMeta(kind: entity|event|interaction, has_more, next_cursor, total=None)
PageCursor(kind: keyset|seq|unit|turn|step, value,
           direction: forward|backward)

typed meta：
  EntityPageMeta / SessionPageMeta / QueuePageMeta / CostPageMeta
  EventPageMeta(truncated, snapshot_required)
  InteractionPageMeta(direction, view_epoch, tool_timings,
                      compaction_operations)
```

```text
没有 universal flat Page DTO；没有 max_bytes / PageBudget / 8 MiB 页选择。
不按字节裁切；单 unit 多大都完整返回。
响应字节/流/压缩由 transport 负责，不属于页面契约。
```

### 4. limit

```text
Entity/Event：limit = 实体行数/原始事件数（正整数）；无字节预算。
Interaction：limit = InteractionUnit 数；默认 20，范围 1..100；
  非法值 fail-visible；至少 1 个完整 unit，最多 limit 个；
  单 unit 无论多大都完整返回；不裁切、不跳过。
```

### 5. cursor 与 has_more

```text
cursor 只指向边界，不允许 offset。
has_more = 请求方向上还有下一页：
  backward => 仍有更旧 unit/行/事件；
  forward  => 仍有更新 unit/行/事件。
next_cursor 只在 has_more=True 时存在；has_more=False 不得携带游标。

before_cursor = 本页最旧选中完整 unit 的 start_seq（仍有更旧 unit 时）；
下一次 before(before_cursor) 会进入候选 unit（候选更旧）。
after_cursor = 本页最新选中完整 unit 的 end_seq（仍有更新 unit 时）；
下一次 after(after_cursor) 会进入候选 unit（候选更新）。
```

### 6. media_ref 与 event.detail

```text
展示记录不内联大 media_base64；media 部分返回 media_ref：
  {event_id, part_index, kind="media", media_type, mime_type,
   retrieval="event.detail"}
media_url / 小 data URL 可按需保留；大 media_base64 不进入展示页。
event.detail(event_id) 始终返回完整原始事件（含原始 media_base64/
media_url/附件），不受任何页选择规则影响。
unit 内不得出现半截 base64/data URL；需要原始媒体时走 event.detail。
只有传输硬限制才允许把整条记录/整个 unit 以 reference/stream 形式返回，
且必须整条，不得返回半截字段。
```

### 7. 非分页集合

```text
BoundedView[T](items, total, complete, bound)
  已知硬上限的完整集合（input_history；bound = input_history_max）。
CompletionView[T](items, mode, prefix, position)
  补全/候选集合（config.keys/sections、agents.options、command.candidates）。
MetadataView[T](items, total)
  元数据小集合（state.list）。

禁止：
  limit=0 表示不分页；
  limit=None 表示全量且无界；
  用 PageResult 包装 BoundedView/CompletionView/MetadataView。
```

### 8. 参数边界

```text
event_page_size：内部事件扫描页条数，不是响应预算；
MAX_PAGE_LIMIT：内部事件页上限；
display_event_page_cache_pages：内部缓存页数；
event.since/stream：原始完整 payload，limit 是原始事件数；
snapshot/show/history：limit 是 InteractionUnit 数。
```

### 9. 已删除的遗留（P4）

```text
DISPLAY_PAGE_MAX_BYTES：已删除；不再以 8 MiB 选择页面。
DISPLAY_FIELD_MAX_BYTES：已删除（无消费者；不再有假告警/假阈值）。
旧 Page DTO/alias/双形：WorkspacePage / SessionPage / QueuePage /
  ApprovalPage / BackupsPage / CostTurnsPage / CostStepsPage / HistoryPage /
  SessionHistoryPage / EventBatch / StateNamespacePage 全部删除；
  无 alias/双读/双写。
```

### 10. 接线与契约验收

```text
product/harness/page.py：PageKind/PageCursor/PageMeta/PageResult/typed meta/
  BoundedView/CompletionView/MetadataView；
product/orch/transcript_view.py：InteractionUnit 选择（1/20/100）、
  cursor/has_more 方向化、缓存键含 direction/cursor/unit_limit/
  base.last_seq/view_epoch；
product/api/display.py：events_since_from_journal -> EventPage；
product/api/runtime.py + product/api/cost_dto.py：cost event/entity 页；
product/harness/service.py：统一转换与视图返回；
CLI 只读 PageResult.items / typed meta。

tests/test_pagination_v2_contract.py：
  页面族/cursor/meta/limit 不变量；旧 DTO 不可导入；非 Page 视图无 cursor/limit；
tests/test_display_turn_pair_budget_contract.py：
  unit 分组/limit 选择/单 unit 超大完整返回/分页连续；
tests/test_display_page_budget.py：缓存键、user-only/partial、Snapshot；
L1/L2 全量。
```
