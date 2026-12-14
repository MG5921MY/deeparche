# DeepArche 模块化重构一致性检查报告

> **⚠️ 冻结声明（2026-08-26 任务D）**：本文件为 2026-07-31 时点的历史
> 审计快照，**此后不再更新**——其后一个月的重构（权限资源模型 v3、
> MCP/Skills 迁 builtin、api 薄壳化、双通道注册、subagent v3 等）
> 不反映在本文件中。当前架构权威来源：
> - `ARCHITECTURE.md`（生成区由 gen_feature_tree.py 维护——机械防漂移）
> - `scripts/check_doc_drift.py`（关键断言校验——见文档头部说明）
> - `.tasks/`（任务级演进记录）
>
> 本文件仅作考古用途保留。

## 检查日期
2026-07-31（更新于 2026-07-31：完成全量迁移审计、bug 修复、职责重构与参考项目对照修复）

## 参考项目对照（2026-07-31 追加 ✅）
以 `.tmp/参考项目/`（Reasonix / kilocode / MiMo-Code）为基准，逐项对照设计逻辑与实现：

| 参考实现 | 我们的适配 | 结论 |
|---|---|---|
| Reasonix `compact.go` 触发级别（0.5/0.8/0.9 + 防卡死） | `CompactionPolicy` 同构实现 | ✅ 正确（缺 0.6 裁剪级别，教学简化） |
| Reasonix `planCompaction` tail 预算 `min(16384, window*0.5)` | 修复前无窗口上限 → 小窗口永不压缩 | ✅ 已修复 |
| Reasonix `pinnableUserTurn`（1500 且 ≤15% window） | 修复前仅 1500 硬上限 | ✅ 已修复 |
| Reasonix `partitionFold`（小用户消息/旧摘要逐字保留） | 同构实现 | ✅ 正确 |
| Reasonix `foldEconomics`（<400 tokens 跳过，force 除外） | 同构实现 | ✅ 正确 |
| Reasonix `estimateTextTokens`（max(runes, bytes/4)） | `estimate_tokens` 同构 | ✅ 正确 |
| Reasonix `summaryTimeout=90s` + 机械折叠兜底 | 修复前无超时（LLM 挂起永久阻塞压缩） | ✅ 已修复（90s 线程超时） |
| Reasonix `normalizeToolSchemas`（工具按名排序哈希） | 修复前 list 不排序 → 工具顺序变化误报缓存未命中 | ✅ 已修复 |
| Reasonix `NormalizeMessages`（args 截断修复） | 后缀尝试（简化版） | ✅ 基本正确（缺括号栈，启发式覆盖常见场景） |
| Reasonix `environment/snapshot.go`（TTL 24h） | 同构（TTL 24h，探测集合不同无需合并逻辑） | ✅ 正确 |
| Kilo `promptCacheKey`（Responses API 显式缓存键） | 修复前把 session_id 塞进 compatible 的 `user` 字段（理论错误：user 是用户标识非缓存键） | ✅ 已修复（移除注入，缓存依赖 system 字节稳定） |
| Kilo `anthropic-messages.ts`（tool_use/tool_result block、≤4 断点） | 修复前 assistant tool_calls 被丢弃 → claude 多轮工具断裂 | ✅ 已修复（tool_use/thinking block + thinking 参数） |
| MiMo-Code reasoning 回传（无状态模式必须回传） | responses 协议修复前丢弃 reasoning_content | ✅ 已修复（reasoning item 回传） |
| DeepSeek usage 缓存字段（prompt_cache_hit_tokens） | 修复前 `_parse_compatible` 只认 OpenAI 风格 | ✅ 已修复（统一 `parse_compatible_usage`） |

## 检查范围
- 源代码：`.tmp-simple/` 目录（最小内核，迁移基准）
- 参考项目：`.tmp/参考项目/`（Reasonix / kilocode / MiMo-Code，设计来源）
- 迁移后代码：`code/deeparche/` 目录
- 检查内容：迁移一致性、功能逻辑、bug 修复、职责归属、参考实现对照

## 1. 迁移一致性结论

### 完全一致（✅）
- **Core 层**：context / safety / hooks / filters / display / compaction / types(Part/Turn/Usage)
- **LLM 层**：adapter（ProtocolAdapter/ThinkingConfig）、client 的重试与流式逻辑
- **Orch 层**：config / mcp / skills
- **CLI 层**：renderer / commands / prompts / main（并修复了原版的重复打印 bug）
- **Builtin 工具**：file_read / file_write / file_edit / shell_execute

### 迁移不一致（已全部修复 ✅）
| 问题 | 严重度 | 修复 |
|---|---|---|
| `StreamEvent` 缺少 `tool_call` 字段（源 adapter.py 有，迁移时丢失）→ 工具调用链路断裂 | P0 | `core/types.py` 补回 `tool_call: dict \| None = None` |
| `CostTracker.from_dict` 丢失 `pricing` 参数（源 harness.py 有）→ `/resume` 崩溃 | P1 | `llm/pricing.py` 恢复参数 + 容错旧数据 |
| `CostTracker.to_dict/from_dict` 调用不存在的 `Usage.to_dict/from_dict` → 每轮自动保存崩溃 | P1 | `core/types.py` 为 Usage 补 `to_dict/from_dict` |
| `CostTracker.format_summary` 用 `input_tokens` 替代 `prompt_tokens`（口径回归） | P2 | 恢复为 `prompt_tokens` |
| `ToolRegistry.aexecute` 异步执行丢失 | P2 | 补回 |
| `AgentLoop` 的 `memory` 参数丢失 | P2 | 补回 |
| `SQLiteSessionManager` 整体丢失 | P3 | 补回（并同步修复全量覆盖语义） |
| `stream_parser.py` 与 `client.py` 重复解析逻辑 | P2 | 收敛为公共 `get_nested` / `parse_compatible_usage` |

### 源设计缺陷（两版共有，已全部修复 ✅）
| 问题 | 严重度 | 修复 |
|---|---|---|
| `SessionManager.save` 增量合并 + CLI 传全量 → 消息指数重复累积（O(n²)） | P0 | `save` 改为全量覆盖语义 |
| loop 的 tool_call/tool_result 事件不带 `tool_call_id` → CLI 计时失效、会话关联损坏 | P2 | 事件携带 `tool_call_id` |
| `ToolRegistry.unregister/filter` 无锁（文档声明线程安全） | P2 | 补锁 |
| `EnvironmentSnapshot` 缓存目录相对 cwd（work_dir 错位） | P3 | 默认改为 `<work_dir>/.deeparche/env` |
| `Session.create` 与 `new_session_id()` 重复实现 | P3 | 统一调用 |
| `--model` 参数未生效（adapter 用环境变量而非 args.model，toml 配置与 CLI 参数失效） | P2 | `cli/main.py` 改为 `model=args.model` |
| 测试/脚本在 Windows GBK 控制台输出 emoji 崩溃 | P1 | stdout 统一 reconfigure UTF-8 |

### 职责归属重构（2026-07-31 追加 ✅）
| 问题 | 说明 | 修复 |
|---|---|---|
| CLI `main()` 内联 100+ 行组件组装（职责应属编排层） | 组件装配是"按配置构建可用 Agent"的可复用逻辑，不属于交互/渲染；CLI 是唯一入口导致其他入口无法复用 | 新增 `orch/bootstrap.py`：`build_agent()` / `BuildConfig` / `AgentComponents` / `default_safety_policy()`；CLI 只保留参数解析 + REPL + 渲染。内置工具注册通过 `register_tools` 回调注入，**orch 层不依赖 builtin，分层规则不变** |
| `DisplayBackend` 接口定义了但未兑现 | 显示接口"一个内核、多个显示"的设计承诺未实现 | `DisplayRenderer` 继承 `DisplayBackend` 并实现 `on_*` 事件方法 |
| `RuntimeConfig` 名存实亡（第 1 级运行时配置未接入） | `/verbose`、`/max-turns` 直接改 args/loop，未走 runtime | 命令同时更新 `runtime.apply_overrides()`，`/config` 显示与命令一致 |
| 跨层私有属性访问（`context._turns`、`tools._tools`） | 破坏封装，压缩/展示依赖私有名 | `ContextManager` 公开 `turns` 属性（读/写）；`ToolRegistry` 公开 `names` / `list_all()`；loop 与 CLI 改用公开 API |
| `/resume` 重置 `/max-turns` 修改 | 恢复会话时 loop 用启动参数重建，丢失会话内修改 | 重建时使用当前 `loop.max_turns` |

### 术语统一（2026-07-31 ✅）
| 问题 | 依据 | 修复 |
|---|---|---|
| `reasoning`/`thinking` 双名称混用（曾致流式推理事件在 loop 分发处静默丢失） | 参考项目官方表述：Reasonix `ReasoningContent` / Kilo `type: "reasoning"` / MiMo `reasoning_content` 内部统一 `reasoning`；`thinking` 仅为 Anthropic 协议特有命名 | 全链路统一 `reasoning`（事件契约/数据层/展示接口），`thinking` 仅保留为协议源字段与兼容输入；新增 `scripts/check_terminology.py` 强制校验；约束写入 `ARCHITECTURE.md`「术语约束」 |

### 理论对齐任务（2026-07-31 ✅）
| 任务 | 依据 | 实现 |
|---|---|---|
| 理论文档第 11 节更新 | 8 段式 prompt 已实测放弃（段变化破坏前缀缓存） | `docs/理论起点/md/Agent 框架的极简理论.md`：改为"缓存友好 system + 注入式上下文"并附说明 |
| `infer_schema(fn)` 类型推断 | 理论原则 4（"从类型注解自动生成 schema，不要手写 JSON"）；参考 legacy `infer_input_schema` 增强 | `core/tools.py`：新增 `infer_schema`（基本类型/Optional/Union/anyOf/Literal/enum/items/docstring 描述/required）；`register`/`add` 的 `parameters` 改为可选，省略时自动推断（显式优先，向后兼容；推断结果静态稳定，不影响缓存） |
| Memory 默认接线 | 空记忆零注入（缓存安全已实测） | `orch/bootstrap.py`：`BuildConfig.enable_memory=True` 默认；`AgentComponents.memory` 暴露；示例更新 |

### 记忆体系最终形态（2026-07-31 ✅）
| 问题 | 依据 | 修复 |
|---|---|---|
| 方案 D（JSONL 记忆工具）虽缓存安全，但记忆不可读/不可编辑、专用检索复杂度高 | 用户决策 + 生产实践（MiMo-Code data/memory 文件、Kilo instruction-context）：记忆 = md 文件 + 现有文件工具；静态指令 = AGENTS.md 加载 | **记忆 = md 文件目录**（默认 `.deeparche/memory/`，两级：project/ 项目全局记忆 + timeline/YYYY-MM-DD/ 时间流记忆）：模型用 file_read/file_edit/shell 维护，人类可读、跨会话持久、零专用代码；目录监视（变更/新增/删除）轻量提醒（内容不注入）；**移除** JSONL 记忆系统（memory.py/FileBackedLongTermMemory/memory_* 工具/记忆类型）；**新增** `orch/instructions.py`（Kilo SystemContext 同构）：AGENTS.md 发现+渲染注入 system（baseline 会话内固定）、FileWatcher 变更检测→提醒追加对话流（不修改 system、内容不注入）、记忆文件同样监视；`build_agent` 集成（enable_instructions/instructions_files/memory_file） |

### 提示词可配置化（2026-07-31 ✅）
| 问题 | 依据 | 修复 |
|---|---|---|
| 内置提示词硬编码不可传入（摘要提示词/loop 反馈/env_block/CLI 框架提示词等） | 用户决策：内置系统提示词应可传入并修改；分层职责（内核=构造参数/编排=BuildConfig/展示=toml） | 内核：`CompactionPolicy(summary_prompt=)`、`AgentLoop(messages=)`（DEFAULT_LOOP_MESSAGES 6 键）；编排：`Session.create(env_block=)`、`render_instructions/render_memory_note/FileWatcher` 模板参数；`BuildConfig` 6 字段透传；展示：`deeparche.toml [prompts]` 节 → CLI 传入；默认值=现状（零回归）；装配期静态（缓存安全）；工具结果契约（Error 前缀）文档化 |

### 沙盒分层 + 检查点回滚 + 安全增强（2026-07-31 ✅）
| 项 | 依据 | 实现 |
|---|---|---|
| DockerSandbox（三模式 + 环境检测三层） | OpenAI Agents/Codex/smolagents 参考；三模式对齐 Codex SandboxPolicy | `core/sandbox.py`：docker CLI 薄封装（~200 行，零 Python 依赖）；read_only/workspace_write/full 三模式；环境检测（CLI→daemon→WSL 提示）；auto 静默降级+提示 / docker 强制模式警告（明确声明沙盒受限）；安全参数纪律（cap-drop/非 root/网络隔离/资源限制） |
| git 快照仓库（检查点/回滚） | Kilo Snapshot 服务 + KiloSessionRevert（独立 --git-dir 仓库，用户 git 零冲突；files() 从消息提取 agent 变更文件） | `orch/checkpoint.py`（SnapshotRepo + extract_changed_files）+ Session.checkpoint 持久化 + CLI /checkpoint /sessions revert；用户项目无需是 git 仓库 |
| 记忆目录写入守卫 | opencode memory-path-guard 思想 | 默认策略 confirm 规则（file_write/edit → .deeparche/memory/* → confirm）；实测 confirm_request 全链路 |
| 权限默认值切换 | opencode 默认 ask（findLast + Wildcard） | `BuildConfig.default_permission`（allow/confirm）+ toml `[safety] default_level` |
| 工作区边界 | 默认只允许工作区内（已有路径守卫）；工作区外需申请 | SafetyPolicy confirm 规则配置示例（example.toml 文档化） |
| tar 快照移除 | harness 型（Kilo/MiMo/Codex）无文件快照；git 快照仓库替代 | 不实现（对齐 harness 型，文档说明） |

## 2. 验证状态（2026-07-31 实测）

- **依赖检查**（`scripts/check_dependencies.py`）: ✅ 通过（含 orch/bootstrap.py，分层规则未破坏）
- **导入测试**（`test_imports.py`）: ✅ 通过（含顶层导出 build_agent/BuildConfig/AgentComponents）
- **功能测试**（`test_functionality.py`）: ✅ 通过
- **单元测试**（`test_loop_unit.py`）: ✅ 通过
- **AgentLoop 集成测试**（`test_agent_loop.py`）: ✅ 通过
- **build_agent 装配验证**: ✅ 缺 api_key 报错、完整装配、自定义策略覆盖、BuildConfig+overrides 合并
- **公开 API 验证**: ✅ context.turns 读写、tools.names/list_all、DisplayRenderer 继承 DisplayBackend
- **CLI 冒烟测试**（`--task` 模式）: ✅ 装配、工具注入、流式消费、错误处理全部正常
- **工具调用链路 / 会话持久化 / tool_call_id 全链路**: ✅ 通过
- **参考项目对照修复验证**: ✅ 小窗口压缩生效、pin 上限窗口约束、工具顺序哈希稳定、摘要 90s 超时、
  claude tool_use/thinking block、responses function_call/reasoning item、usage 统一解析（均实测通过）

## 3. 总体结论

- 所有迁移不一致、源设计缺陷、职责归属问题均已修复并验证。
- 参考项目（Reasonix / kilocode / MiMo-Code）的设计逻辑逐项对照，
  适配正确性已确认；发现的 6 处适配偏差（tail 预算、pin 上限、摘要超时、
  工具哈希、缓存键注入、协议工具转换）已全部修复。
- `code/deeparche` 功能完整覆盖 `.tmp-simple`，架构职责更清晰：
  内核（core）纯算法 → LLM 层协议隔离 → 编排层（orch）组合与总装 → 展示层（cli）交互渲染。
- 全部测试在 Windows 原生控制台通过（无需设置 PYTHONIOENCODING）。
- `code/deeparche` 可以接替 `.tmp-simple` 作为完整的新内核。
