# CHANGELOG

> 版本历史（D2 2026-09-18——从 `__init__.py` 版本注释迁移；**版本单一来源
> 仍是 `__init__.py::__version__`**，本文件为人类可读全文）。
> 分级：稳定契约见 `CONTRACT.md`；协议细节见 `docs/协议规范/`。
>
> **两条发行硬规矩（2026-10-19 用户裁定，闸门强制）**：
> 1. **每版必声明缓存纪元**——最新版段必须含 `工具数` / `system_norm_sha256` /
>    `tools_sha256` 三行（谓词见 `scripts/check_cache_epoch.py`，缺声明即**判红**）。
>    起因：`0.38.1` 段漏声明，到 `0.38.2` 实测值与 `0.38.0` 声明已不同 ⇒ 变化点
>    无法从声明面定位。
> 2. **每版必打 tag**（`v<版本号>`，annotated）并随推送一起推到远端——tag 自
>    `v0.38.2` 起恢复（此前 `v0.32.3` 之后停过一段时间）。

## 0.58.0（2026-12-30 公开发布）

> 状态：**公开发布**。本版为 0.56.0 之后的累积版本：取消与生命周期、流式会话
> 读取与子代理、记忆工具、只读会话查看、工作区配置与命令行行为、README 安装说明。

### 能力变更

- 取消与生命周期：`Ctrl+C` 可立即返回输入提示；取消会及时中止进行中的模型流与
  工具调用，并在生命周期内完成后台清理与子代理级联；新增
  `turn.cancel_and_wait()` 用于等待取消完全收口。
- 流式会话读取：`session.read()` 在保留持久快照的同时支持 `event.follow()`
  增量事件流；新增 `LiveEvent` 与共享 `HarnessHost`，子会话同样支持实时事件
  跟随；读取句柄明确区分持久快照、实时订阅与运行时附着能力，并保持只读语义。
- 子代理：新增完整的子代理工具集与 `/subagent list|add|remove|cancel` 命令；
  名单按会话持久化，采用单活跃写租约、统一的 `sub-<12hex>` 标识与独立费用展示；
  新增 `/sessions tag <session_id> <main|subagent>`；fork 共享原父子会话并继承
  回滚与快照能力。
- 记忆工具：以 `memory`（会话/项目/全局结构化记录）和 `memory_docs`
  （项目/全局 Markdown 文档）取代原 `recall` 工具，支持搜索、读取、保存、删除
  与列表；新增 `memory` 的 `action="list"`、单字中文搜索、显式截断提示与
  `[tools.memory]` 的字节/页脚预算配置；记忆按需调用，不自动注入。
- 只读会话查看：新增 `session_view` 工具，提供 `list_workspaces`、
  `list_sessions`、`read`、`search` 四个动作，可按视图、标签、游标与锚点读取或
  检索对话、工具调用与结果，并受输出预算约束；`[tools.session_view]` 提供范围、
  分页、字符、扫描与超时等 15 项配置。
- 工作区与配置：配置读写统一到当前生效的配置源；`/workspace add|rename|remove`
  写入当前工作区的配置源；`/config unset` 保留原文件换行风格；配置示例补充取值
  范围说明，`result_truncate_limit = 0` 明确表示禁用输出裁剪。
- 命令行：`/t` 与 `/N` 的输出历史使用 0 基编号（`#N`），帮助文本已明确说明；
  `/provider` 与 `/model` 拒绝不适用于对话的供应商协议时返回明确的用户错误，
  不中断 `--exec` 后续命令。
- 文档与示例：README 增加 `pip install deeparche` 与
  `pip install deeparche-platform` 安装说明，以及 CLI 启动预览截图；配置示例与
  Python 示例已同步当前行为。

### 验证

- 公开面导出检查 P0/P1=0。
- 公开测试套件通过；两档 wheel + sdist；`check_dist_manifest`；
  干净 venv wheel smoke。

### 缓存纪元

| 项 | 0.56.0 | **0.58.0** |
|---|---|---|
| 工具数 | 40 | **44** |
| `system_norm_sha256` | `c4e932604d074776…` | **`c4e932604d074776…`** |
| `tools_sha256` | `6c0a8ad8136bc842…` | **`98d2ca61a588aa02…`** |

## 0.56.0（2026-12-27 公开发布）

> 状态：**公开发布**。本版为 0.55.0 之后的版本：webfetch 私网访问策略配置、
> 工具错误提示优化、README 设计哲学与英文副本。

### 能力变更

- webfetch 私网访问策略：`[tools.webfetch]` 新增 `block_private_addresses`（默认 `true`）与 `allowed_private_hosts`（默认 `[]`）。默认拒绝解析到私网、回环、链路本地、保留与元数据地址的请求。`block_private_addresses = false` 时不再执行 DNS/IP 私网预检（包含回环、链路本地、保留与元数据地址）。`allowed_private_hosts` 支持精确主机名、`*.suffix`（仅子域）、字面 IP 与 IPv4/IPv6 CIDR，未列出的私网地址仍会被拒绝；非法条目告警并忽略；重定向逐跳复用同一策略；`webfetch` 与 `webfetch_mutate` 共用该配置。
- 错误提示：URL 为空、缺少协议、协议不受支持分别给出明确提示；无效地址记录、未声明内容类型与 headers 类型错误提示更清晰。
- 文档：README 新增「设计哲学」，并提供 `README.en.md` 英文副本，与中文版互链。

### 验证

- 公开面导出检查 P0/P1=0。
- 公开测试套件通过；两档 wheel + sdist；`check_dist_manifest`；
  干净 venv wheel smoke。

### 缓存纪元

| 项 | 0.55.0 | **0.56.0** |
|---|---|---|
| 工具数 | 40 | **40** |
| `system_norm_sha256` | `c4e932604d074776…` | **`c4e932604d074776…`** |
| `tools_sha256` | `6c0a8ad8136bc842…` | **`6c0a8ad8136bc842…`** |

## 0.55.0（2026-12-27 公开发布）

> 状态：**公开发布**。本版为 0.54.0 之后的累积版本：审批配置与命令确认、
> 回滚与快照、默认工作区及配置加载。

### 能力变更

- 审批与命令确认：工具审批开关统一为 `tool_confirmation`；新增
  `command_confirmation` 控制命令确认（默认开启，关闭后仅跳过命令确认，
  不影响工具审批）。`/approval status` 同时显示两项，`/approval mode`
  仅控制工具审批。
- 回滚与快照：回合回滚默认恢复该回合修改的文件，同时保留完整快照记录；
  checkpoint 恢复其后的完整回合文件；fork 继承完整回滚与快照能力；
  会话恢复统一处理待恢复日志与失败补偿。
- 默认工作区：新增 `[workspace].default`；当前配置源提供默认工作区，
  显式 `--work-dir` 优先；默认工作区仍遵循目录与信任校验；帮助、版本、
  配置初始化与认证不触发默认工作区解析。
- 配置与环境变量：支持当前配置源的 `.env`；环境变量解析统一缺失策略、
  类型转换与来源记录；配置管理支持环境变量引用写入、冲突保护、备份、
  恢复与回滚；认证复用同一安全写入路径。
- 文档、示例、测试与 feature tree 同步；不新增第三方依赖。

### 验证

- 公开面导出检查 P0/P1=0。
- 公开测试套件通过；两档 wheel + sdist；`check_dist_manifest`；
  干净 venv wheel smoke。

### 缓存纪元

| 项 | 0.54.0 | **0.55.0** |
|---|---|---|
| 工具数 | 40 | **40** |
| `system_norm_sha256` | `c4e932604d074776…` | **`c4e932604d074776…`** |
| `tools_sha256` | `6c0a8ad8136bc842…` | **`6c0a8ad8136bc842…`** |

## 0.54.0（2026-12-24 公开发布）

> 状态：**公开发布**。本版为 0.53.0 之后的累积功能版本：分页标准 v2、
> 工作区启动信任、压缩 hard/soft 与 checkpoint 守卫、Model Call prompt 分层、
> 项目 recall 与会话记忆、write/edit 回执、resume 模型锚、命令补全 active marker。

### 能力变更

- 分页标准 v2：新增统一 `PageResult` / `PageMeta` / `PageCursor` /
  `InteractionUnit` 分页契约；entity / event / interaction 视图采用 keyset、
  sequence、unit、turn、step 游标；非分页视图归位为 BoundedView /
  MetadataView / CompletionView。
- 工作区启动信任：新增 canonical `startup_trust` 入口，CLI 启动门禁统一使用；
  `--allow-workdir` 一次性放行并记录审计。
- 压缩：摘要分类为 hard invalid / exact / soft_fallback；`schema_status`
  贯穿摘要结果、事件、上下文与展示；checkpoint 守卫覆盖 exact/soft/hard。
- Model Call：prompt 输入统一为 `prompt_system` / `prompt_user` 四键；
  未配置层使用内置默认；拒绝旧 `prompt` / `summary_system_prompt` 键。
- 项目 recall 与会话记忆：新增 `memory` 工具（search/read/save/forget）；
  会话记忆落盘 `.state/memory.json`；工具层 BM25 与相对分数下限；不自动注入。
- 文件工具：write/edit 回执按实际 encoded bytes 报告原/新大小；
  `write_text` 返回实际写入字节数。
- resume 模型锚：`sync_model_anchors` 单点同步 `model_ref` 与子代理 active_spec；
  恢复不再继承启动模型。
- 命令补全：`CommandDef.extensions` 由命令自身提供 completion active；
  当前候选以 ASCII `*` 标记，active 不进入补全值或输入内容。
- 文档、测试、feature tree、契约同步；不新增第三方依赖。

### 验证

- L1 254/254；L2 `DACH_SLOW_CACHE=1` 200 轮 + `projection_bench_10k`；
  L3 `stress_300 --turns 3000` `prefix_breaks=0` + `recovery_bench_3000`。
- 两档 wheel + sdist；`check_dist_manifest`；干净 venv wheel smoke。
- 公开面导出检查 P0/P1=0。

### 缓存纪元

| 项 | 0.53.0 | **0.54.0** |
|---|---|---|
| 工具数 | 39 | **40** |
| `system_norm_sha256` | `c4e932604d074776…` | **`c4e932604d074776…`** |
| `tools_sha256` | `3c2720145cb25272…` | **`6c0a8ad8136bc842…`** |

## 0.53.0（2026-12-20 公开发布）

> 状态：**公开发布**。本版为 0.50.10 之后的累积版本：会话存储与生命周期、
> 展示与读取模型、文件工具命名、工具状态只读访问与进程级状态观察、
> 迁移管理面。

### 能力变更

- 会话存储：每会话 SQLite 存储；平台统一 `SessionStore` /
  `EventJournalPort`，`FileSessionStore` 保留为文件后端；新增显式会话迁移
  工具，`.state` / `uploads` 归入会话目录，fork / copy / move / delete 使用
  同一存储契约。
- 会话写栅栏与分支：generation / fence 与后台操作 token；fork、revert、
  undo 接入会话 mutation fence；fork 使用 head / 事件前缀物理复制。
- 展示与读取：以完整问答对为最小展示单位，8 MiB 页预算，媒体与长内容按需
  `event.detail`；历史、状态、事件与配置备份支持游标分页；只读会话视图
  使用 durable `SessionReadHandle` 与 Host live observer。
- 计时与通知：回合/步骤计时聚合为 `TurnTiming` 写入 `sys_turn_meta.timing`；
  自动压缩以 `sys_internal` start/end 通知。
- 文件工具：模型面向名称统一为 `read` / `write` / `edit` / `grep` / `glob`；
  Python handler、配置与 `builtin:file` 保持不变；旧名称不再接受。
- 工具状态访问：`HarnessService.state` 提供只读 `list` / `read` / `watch`；
  `StateWatchHub` 以进程级单轮询线程观察会话 `.state/`，支持 revision 去重与
  可见的生命周期错误；不写入 EventLog 或上下文。
- 会话删除：主 writer EventJournal 生命周期归入会话作用域；删除失败显式
  返回，不静默吞掉占用或 I/O 错误。
- 迁移管理：`deeparche.product.migrations` 提供稳定 registry 与
  `deeparche-migrate-sessions` 入口；迁移只显式执行，不自动迁移。
- 0.52.1 修复：能力快照并发、FileLock 初始化重试、压缩 usage 边界。
- 文档与致谢同步；测试覆盖存储、展示、状态访问、删除与迁移路径。

### 验证

- L1 249/249；L2 `DACH_SLOW_CACHE=1` 200 轮 + `projection_bench_10k`；
  L3 `stress_300 --turns 3000` `prefix_breaks=0` + `recovery_bench_3000`。
- 两档 wheel + sdist；`check_dist_manifest`；干净 venv wheel smoke。
- 公开面导出检查 P0/P1=0；公开 suite 249/249（WSL 原生副本，81.9s）。

### 缓存纪元

| 项 | 0.50.10 | **0.53.0** |
|---|---|---|
| 工具数 | 39 | **39** |
| `system_norm_sha256` | `c4e932604d074776…` | **`c4e932604d074776…`** |
| `tools_sha256` | `ccf9aafdfc4de2d0…` | **`3c2720145cb25272…`** |

## 0.50.10（2026-12-14 公开发布）

> 状态：**公开发布**。本版为 0.50.9 之后的增量版本：CLI 补全统一候选链与完整候选数据、
> 路径补全覆盖提升。

### 能力变更

- CLI 补全：业务命令参数/子命令统一消费 Harness `CliControl.candidates`
  （唯一 resolver）；命令名/本地命令/路径补全保留 CLI 本地 resolver；
  修复 workspace/mcp/persistent/cleanup 空候选与 workspace 全量列表卡顿；
  中间光标按完整 token 替换。
- event 候选：`/sessions fork|revert event` 候选改为完整 rows（不再固定 100 条），
  按 session/context/journal/`event_version` 只读缓存失效；
  `event_targets(limit>0, before_seq)` 公共分页语义不变。
- `/sessions` 候选：恢复 1.0s TTL（`session_mgr`/`work_dir` 变化失效）；
  `sessions()` 公共语义不变。
- `/t` 补全：使用完整 `OutputHistory`（不再截取最近 20 条）。
- `/config backups`：超过 10 条时提示剩余数量与 `--ids`。
- 路径补全：上限 50 → 500（只列目录）。
- 测试：补齐命令补全、API 契约、CLI 装配、Harness 服务与 `/config` 回归。

### 验证

- L1 230/230；L2 `DACH_SLOW_CACHE=1` 200 轮 + `projection_bench_10k`
  （median<50ms / p95<80ms）；L3 `stress_300 --turns 3000` `prefix_breaks=0`
  + `recovery_bench_3000`。
- 两档 wheel + sdist；`check_dist_manifest`；干净 venv wheel smoke
  （`deeparche --version == 0.50.10`、`--help` rc0）。

### 缓存纪元

| 项 | 0.50.9 | **0.50.10** |
|---|---|---|
| 工具数 | 39 | **39** |
| `system_norm_sha256` | `c4e932604d074776…` | **`c4e932604d074776…`** |
| `tools_sha256` | `ccf9aafdfc4de2d0…` | **`ccf9aafdfc4de2d0…`** |

## 0.50.9（2026-12-14 公开发布）

> 状态：**公开发布**。本版为 0.50.6 之后的能力累积版本：step 成本只读投影
> 与实时通知、fork 物理复制与事件前缀、agents 候选 live、渠道私有配置目录、
> 压缩/cleanup 与回合时间框、CLI/Harness 公共面收口。

### 能力变更

- 输入历史：产品 API 与跨进程锁（会话输入历史单源，跨进程恢复一致）。
- 工具执行耗时：统一记录工具执行时长，CLI resume 复用同一口径。
- CLI：修复 resume 路径，保持与交互式会话一致的装配。
- 会话时间线分支：fork/revert/undo 统一为时间线分支语义。
- 回滚：scope-first revert、用户轮次回滚标记、checkpoint 独立。
- fork：物理克隆与事件前缀快照；补齐 head fork ledger，修正空前缀成本与 keepalive 口径。
- agents：候选 live discovery 单源 helper；`[agents]` 目录设置接入 API/Harness/CLI 并保持一致。
- 渠道：渠道私有配置目录路径与启动快照；渠道工具默认读取根 `[tools.<pack>]` 配置。
- 压缩/cleanup：摘要隔离为 text 通道、输入规范化与 8 段骨架、输出预算 fail-closed、
  传输层按 `max_retries` 重试；cleanup 支持 reasoning 历史清理与 selector/config。
- CLI/会话：新会话与恢复会话统一回合时间框；会话配置快照与 resume 恢复闭合；
  `/agent` 后 `/model`/`/provider` 不再重置 active_agent；成本账本 resume 投影与
  历史累计修复；InputQueue 归属会话并统一入队/命令单源。
- 工具/命令面：file_glob 花括号展开与过滤状态单行化；命令面 CLI/Harness 公共面
  收口与全量真实测试；examples harness quickstart 与静态守卫。
- step 成本：新增 `StepCostView` 与 `cost.steps` 只读投影（EventLog
  `step_usages`/`step_pricing` 单一真源）；支持 `turn_id`/`before_step_id`
  历史分页，以及 `event_id`/`step_id` 当前 Context 热窗口单事件查询
  （未命中显式返回 `not_in_hot_context`，不自动全量扫描）；回合结束
  对账直接使用 `done.cost.entries`。
- step 通知：core 在 assistant 事件 durable 后产出 `step_ready`
  （仅新 step；携带 `step_id`/`step_index`/`assistant_event_id`/`turn_id`
  + 单次调用 usage，不携带 cost/pricing）；取消/终态不复制既有 step，
  中断 partial 已 durable 的 step 可查，未收到 done usage 的 step 不伪造。
- 边界：`StepCostView` 归产品层 `product/orch/cost_view.py`；底座
  `llm/pricing.py` 仅保留通用计费原语，新增平台纯度守卫。
- 致谢：补充 MiniMax Code（fork 前缀快照、settled prefix、失败补偿设计参考）。
- 文档/测试：ARCHITECTURE、CONTRACT、integration、feature_tree 同步
  `step_ready`/`cost.steps` 契约；补齐产品 API、Harness、CLI、成本账本、
  golden trace 与命令面回归；归档 WebUI 渠道/打包评估。

### 验证

- L1 230/230；L2 `DACH_SLOW_CACHE=1` 200 轮 + `projection_bench_10k`；
  L3 `stress_300 --turns 3000` `prefix_breaks=0`。
- 两档 wheel + sdist；`check_dist_manifest`；干净 venv wheel smoke
  （`deeparche --version == 0.50.9`、`--help` rc0）。

### 缓存纪元

| 项 | 0.50.6 | **0.50.9** |
|---|---|---|
| 工具数 | 39 | **39** |
| `system_norm_sha256` | `c4e932604d074776…` | **`c4e932604d074776…`** |
| `tools_sha256` | `81a2f07f130ad7d3…` | **`ccf9aafdfc4de2d0…`** |

## 0.50.6（2026-12-05 内网）

> 状态：**公开发布**。
> 本版修复会话持久化生命周期：启动、`/new`、`/cd` 的新会话先为内存 pending，
> 第一次有效命令/对话后才物化 journal + 索引；旧 event-only 会话不兼容、不迁移。

### 会话持久化

- 启动无输入 / `/new` 无输入 / `/cd` 新会话：不创建 `events.jsonl`、`session.json`、lock。
- 第一次有效命令：产品命令分发层统一 materialize，写入 `SystemPromptSpec`。
- 第一次对话：既有 `run_turn` 通用 ensure 落盘。
- `/sessions resume`、`/sessions fork` 既有 durable 路径保持。
- 平台层不新增产品 pending 策略；产品层单一物化入口。

### 缓存纪元

| 项 | 0.50.5 | **0.50.6** |
|---|---|---|
| 工具数 | 39 | **39** |
| `system_norm_sha256` | `c4e932604d074776…` | **`c4e932604d074776…`** |
| `tools_sha256` | `81a2f07f130ad7d3…` | **`81a2f07f130ad7d3…`** |

## 0.50.5（2026-12-04 公网自动发布）

> 状态：**公开发布**（内网基线 + TestPyPI 首次自动发布验证 + 公网 PyPI 自动发布）。
> 本版为发布自动化/发行元数据补丁：接入 GitHub Release/Trusted Publishing 自动发布，
> 固化公开 PyPI 文档语义；不改运行时产品逻辑、协议适配、工具策略或配置语义。
> refusal 三协议完善仍按 DEC-000117 后置，不在本版范围。

### 发布自动化

- `.github/workflows/publish.yml`：`release.published` / `workflow_dispatch`；
  构建两档 wheel + sdist，经 `pypi` / `testpypi` Environment 审批后 Trusted Publishing；
  不使用长期 PyPI Token。
- 首次发布按 TestPyPI → 公网 PyPI 顺序验证；后续常规发布不再固定走 TestPyPI。
- 公开文档 PyPI 状态与 release 说明同步更新。

### 发行元数据

- `__version__` 升级到 `0.50.5`。
- 0.50.5 wheel/sdist 使用修正后的公开 README/RELEASE_POLICY 元数据，
  修正 0.50.4 tag 快照中“尚未发布到公网 PyPI”的旧描述。

### 缓存纪元

| 项 | 0.50.4 | **0.50.5** |
|---|---|---|
| 工具数 | 39 | **39** |
| `system_norm_sha256` | `c4e932604d074776…` | **`c4e932604d074776…`** |
| `tools_sha256` | `81a2f07f130ad7d3…` | **`81a2f07f130ad7d3…`** |

## 0.50.4（2026-12-04 公网候选）

> 状态：**公网候选**（未发布、未 tag、未 package、未 push 公网、未 GitHub Release、
> 未 conda；public_main 本地测试基线待建立）。
> 本版为 0.50.4 公网基准候选：版本号与公开文档基线同步；不改运行时产品逻辑、
> `dist.toml`、`public_paths` 或 CI；缓存纪元与 0.50.3 一致。

### 公开基线

- `code/deeparche/__init__.py`：`__version__` 升级到 `0.50.4`（版本单一来源）。
- `docs/public/constraints.md`：当前观测基线同步到 0.50.4 / 39 工具，
  保留 0.46.0 / 38 工具的历史观测语义。
- 候选 commit 仅含版本/CHANGELOG/公开约束文档；随后从该候选构建 public tree
  并建立本地 `public_main` orphan 测试基线；不 tag/package/内部 Release/push。

### 缓存纪元

| 项 | 0.50.3 | **0.50.4** |
|---|---|---|
| 工具数 | 39 | **39** |
| `system_norm_sha256` | `c4e932604d074776…` | **`c4e932604d074776…`** |
| `tools_sha256` | `81a2f07f130ad7d3…` | **`81a2f07f130ad7d3…`** |

## 0.50.3（2026-12-03 内网发布）

> 状态：**内部发布**（Forgejo；未公网、未 GitHub Release）。
> 本版为内部补丁：空 assistant 严格 content 形状修复、Responses/Claude 投影守卫、
> 测试热点减负；不改 0.50.2 已发布 tag/release，不创建 public_main。

### 空 assistant 严格 content 形状修复

- `core/context.py` 序列化：assistant 无 `tool_calls` 时保留 `content: ""`（不再压成
  null）；仅有 `tool_calls` 的 assistant 仍为 `content: null`；reasoning-only
  assistant 保留 `reasoning_content` + `content: ""`。
- `llm/protocols/compatible.py` Chat 请求归一化：复制 assistant 消息后，
  无 `tool_calls`/`function_call` 的 null/空 content -> `""`；有工具调用时空
  content -> `null`；`reasoning_content`/`refusal` 等其余键原样保留；不修改
  调用方 messages。
- Responses/Claude 投影守卫：空 assistant 不得产生 `content: null` / 空 text block；
  三协议正常正文与既有 wire 形状不变（`test_adapter_protocol.py` /
  `test_context_cache_p0.py`）。
- G4 黄金轨迹按严格形状机械闭包更新（reasoning-only `content: ""`），不削弱断言；
  G1/G2/G3 未改。

### 测试热点减负

- `run_all_tests.py`：Windows 默认并发 14 + DLL 预热/ramp + 长套件优先提交，
  降低调度尾延迟；测试内容与 EXCLUSIVE_SUITES 未变。
- `test_cli_config_workspace.py` 隔离前置加载用例 HOME；
  `test_cli_integration.py` / `test_code_index_pack.py` / `test_revert.py`
  降低重复子进程开销。测试与运行器不进入发行 wheel，产品运行时逻辑不变。

### 发布门禁

- 候选 commit 仅含 `__version__` 与本节；版本 commit 后执行 L1/L2/L3，
  结果记录于发布报告；已内网发布（tag `v0.50.3`；未公网、未 GitHub Release）。

### 缓存纪元

| 项 | 0.50.2 | **0.50.3** |
|---|---|---|
| 工具数 | 39 | **39** |
| `system_norm_sha256` | `c4e932604d074776…` | **`c4e932604d074776…`** |
| `tools_sha256` | `81a2f07f130ad7d3…` | **`81a2f07f130ad7d3…`** |

## 0.50.2（2026-12-02 内网发布准备）

> 状态：**发布准备**（未发布、未 push、未 tag、未 Release）。
> 本版为内部补丁：完成 P1-P5 残余修复（子代理 persistent id、revert no-hash、
> 跨进程 session lease、hot_reload/MCP 事务、file 工具编码与状态提示），
> 不改 0.50.1 已发布 tag/release，不创建 public_main。

### P1：子代理 persistent id 恢复统一

- 新增统一恢复入口 `core/context.py::restore_persistent_entries`：内部
  `entry_id` 合法则复用，`level`/`managed_by` 同源恢复；缺失/非法 id 重新生成。
- `orch/resume.py` 与 `orch/subagent.py` 共用该入口，删除子代理手写
  `inject_persistent` 循环；主会话与子代理 resume 的 persistent id 不再漂移。

### P2：revert files-only no-hash 预览与能力前置

- `actions/revert.py`：files-only + files 非空 + 无 hash ⇒ 预览明确
  “文件：无法回滚（目标点无可用文件快照）”；confirm 前 `user_error`，
  不压栈、不生成空 undo 条目、不写状态。
- files-only + files 为空 ⇒ “文件：无变更”；有 hash ⇒ “文件：恢复 N 个”；
  both no hash ⇒ 明确文件不可恢复、上下文仍回退；context-only 保持现状；
  预览/确认/执行三者一致。

### P3：跨进程 session lease

- 新增 `orch/session_lock.py`：`SessionLease.acquire` / `release` /
  `SessionBusy(owner)`；Windows `msvcrt.locking(LK_NBLCK)`，macOS/Linux
  `fcntl.flock(LOCK_EX|LOCK_NB)`；owner 元数据含 pid/host/started_at/session_id。
- 产品 writable 路径统一经 `SessionStore`/`SessionRuntime` lease：acquire 后
  重新 load 最新 events/checkpoint；`writer_epoch` 放 lease/owner，旧 runtime
  拒绝写入并重载；只读实例不阻塞；crash/kill 由 OS 自动释放，不静默抢占。
- 接入 `SessionRuntime.open`、CLI `--session`、`/sessions resume|detach|promote|
  new|fork` 与 assembly 子会话独立 sid 租约；锁文件集中在 `sessions/.locks/`。

### P3a：session lock 目录布局

- 锁与 owner 元数据改为每会话目录：`sessions/.locks/<safe-sid>/writer.lock`
  与 `sessions/.locks/<safe-sid>/writer.json`；`writer.lock` 承载 OS 锁
  （存在不代表被持有），`writer.json` 仅作诊断
  （pid/host/started_at/session_id/writer_epoch）。
- `_lock_component` 校验 `<safe-sid>` 为单一路径组件；超长 session_id 用
  `sha256` 前 32 hex 稳定替换，原始 `session_id` 保留在 `writer.json`。
- 旧扁平 `<sid>.lock` / `<sid>.owner` 不读取、不迁移、不参与判定；锁算法、
  EventJournal、Usage/CostTracker 未改。

### P4：hot_reload product pack 与 MCP 事务

- hot_reload 实现迁入 `product/tools/packs/hot_reload`（`product:hot_reload`）；
  `/reload` 作为系统控制命令全局 always-on，不受 `[tools.policy]` 影响；
  `builtin:hot_reload` 删除，旧引用 fail-visible。
- `MCPManager` 增加 prepare/stage/commit/abort 事务：全部新连接成功才停旧、
  切 owner、发布工具面；失败停止新连接并保留旧工具面；`aggregate_configs`
  保留 partial 诊断。

### P5：file 工具编码保真与状态提示

- ignore 文件经 `builtin/file_io.py` 按 `[tools.file] text_encodings` 解码；
  存在但不可解码/二进制 fail-visible，不存在跳过；`file_tools`/`list_tree`/
  `repo_map`/`code_index`/`checkpoint` 注入同一编码策略。
- `file_glob` 仅在空结果提示 ignore/SKIP_DIRS/hidden 与 `no_ignore=true`，
  非空保持纯路径；`file_grep` files_only/count_only 补齐大小写/过滤/上限/
  命中/offset 状态；同步 `no_ignore`、`feishu_send_media`、`subagent_steer`、
  `file_read` 目录列举文案。

### P7：cost 估算缓存命中显示统一

- `llm/pricing.py` 新增 `CostTracker._cache_rate_text`，`format_summary` 与
  `format_full` 共用同一显示口径：有缓存数据 + 估算 ⇒ `~X.X%（估算）`；
  无缓存数据 ⇒ `N/A（无缓存数据）`；字段矛盾 ⇒ `N/A（⚠ usage-异常）`；
  全部真实 ⇒ `X.X%`。
- `/cost` 移除 `deepseek compatible`、服务端未返回 usage、API 异常等具体原因
  文案，估算只以中性 `~` 前缀与“（估算）”标记；summary/full 对同一状态逐字一致。
- `test_pricing.py` 增加估算/无缓存/精确/矛盾与 summary/full 同源断言；不改
  Usage/CacheStats/成本公式/压缩语义。

### 发布门禁

- L1：214/214（193 套件 + 21 检查；runner 106.1s / wall 111.7s）。
- L2：`DACH_SLOW_CACHE=1` 214/214（runner 105.7s / wall 111.0s）；
  projection_bench_10k median 14.715ms / p95 15.444ms（median<50ms、p95<80ms）。
- L3：stress 3000 `prefix_breaks=0` / RSS peak 48.4MB / slope 0.00225MB·turn⁻¹ /
  3000 轮投影 0.094ms；recovery_bench_3000 0.3411s / peak 7.18MB / build_ok=true。
- static 7 项 PASS；0.50.2 两 wheel + `check_dist_manifest` PASS。
- 未发布、未 push、未 tag、未创建 public_main。

### 缓存纪元

| 项 | 0.50.1 | **0.50.2** |
|---|---|---|
| 工具数 | 39 | **39** |
| `system_norm_sha256` | `c4e932604d074776…` | **`c4e932604d074776…`** |
| `tools_sha256` | `99590079af0e339d…` | **`81a2f07f130ad7d3…`**（P4 hot_reload 迁 `product:hot_reload` pack + P5 file/steer/feishu 描述文案更新） |

## 0.50.1（2026-12-02 内网发布）

> 状态：**内部发布**（Forgejo；未公网、未 GitHub Release）。
> 本版只修正公开发布文档与元数据，不改运行时产品逻辑、dist.toml、
> public_paths 或 CI；缓存纪元与 0.50.0 一致。

### 文档与元数据

- `pyproject.toml`：恢复官方公开仓库 URL（Homepage/Repository/Issues =
  `https://github.com/MG5921MY/deeparche` 及 `/issues`），增加防误改注释；
  删除分散的内部任务/私有文档注释引用，仅保留一个维护者映射指针。
- 新增内部维护者私有引用映射（不随公开发行内容导出），记录原引用、
  公开侧处理与内部依据；私有文档区增加维护者入口。
- `docs/public/constraints.md`：当前观测基线同步到 0.50.1 / 39 工具，
  保留 0.46.0 / 38 工具的历史观测语义。
- `SECURITY.md`：Security Advisory 入口改为官方地址。
- `code/deeparche/tests/test_public_snapshot_check.py`：增加 pyproject 官方 URL
  精确值 + 零占位回归守卫（既有套件内，不增加测试套件）。
- `code/deeparche/tests/test_command_args.py`：Windows 路径夹具改用中性
  `C:\Work`，保持反斜杠/空格/引号/未闭合引号/path_rest/quote/parse 全部断言。
- 发布门禁：L1 213/213；L2 213/213 + projection median 13.843ms/p95 14.076ms；
  L3 stress 3000 breaks=0 / RSS peak 48.2MB / recovery 0.3257s；
  public staging P0/P1=0；0.50.1 两 wheel + manifest PASS。

### 缓存纪元

| 项 | 0.50.0 | **0.50.1** |
|---|---|---|
| 工具数 | 39 | **39** |
| `system_norm_sha256` | `c4e932604d074776…` | **`c4e932604d074776…`** |
| `tools_sha256` | `99590079af0e339d…` | **`99590079af0e339d…`** |

## 0.50.0（2026-12-02 内网候选）

> 状态：**发布候选**（内网 Forgejo；未发布、未 tag、未 push；版本单一来源为 `__init__.py::__version__`）。
> 状态注记（0.50.1 补记）：本段“发布候选（未发布、未 tag、未 push）”及文末
> “发布候选尚未执行 package/Release/tag/push”均为 release 前文案，保留为当时记录；
> v0.50.0 已于 2026-12-02 内网发布（release commit `56392c6a`，tag `v0.50.0`，
> Forgejo Release 53355），**tag 不重写**。现行状态以 0.50.1 段为准。
> 0.50.0 工具策略重建的 Phase 1：`[tools.policy]` 六字段、单一 effective
> policy、注册期资源/包整包跳过、视图层 only/exclude。
> Phase 2（智能体配置）：字段注册表 + 合并状态机、键对齐、`[prompts]`
> 整表覆盖 + `[model_calls]` section 级覆盖、agent 配置去 model、mode
> 收窄为 primary|all、删除内联 `[agents.<name>]`、路径先绝对化再合并。

### Phase 2：智能体配置（0.50.0）

- 新增 `product/orch/agent_config.py`：`FieldSpec` 注册表（state /
  override / extend / policy / replace 五策略）+ 合并状态机；新增字段只加
  `FieldSpec`。
- 键对齐：`max_turns` → `[agent].max_turns`；`loop_messages` →
  `[prompts].loop_messages`；`summary_prompt` →
  `[model_calls.summarize].prompt`；tools/skills/mcp/hooks 使用主配置
  section 形状 + `paths_mode`/`directories_mode`/`servers_mode`。
- `[prompts]`：agent 未提供 → 全局；提供 → **整表覆盖**（不做 key merge；
  缺失键走内置默认）。
- `[model_calls]`：agent 未提供/空表 → 全局；提供 → **section 级精准覆盖**
  （每个出现的 `[model_calls.<name>]` 整体替换同名 section；未出现的
  section 继承全局；section 内不做 key merge）。agent 级 `MODEL_CALL_KEYS`
  补齐为 handler 完整键集（通用 12 键 + reviewer 判别型 `backend` /
  `uncertain_band` / `instructions`），类型/枚举 fail-visible。
- `AgentPreset` 删除 `model`；`SubAgentConfig` 删除 `model` /
  `summary_prompt` / `loop_messages`，新增 `model_calls` 与
  `tools_mode`/`skills_mode`/`mcp_mode`/`hooks_mode`。运行期 subagent
  调用的 model/provider 参数保留。
- `mode` 仅 `primary|all`（默认 all）；内置 code = all；删除
  `resolve_subagent_system` 的 code setdefault 与 `agent_options` 的
  synthetic code fallback；内置来源唯一 = `product/agents`。
- 删除内联 `[agents.<name>]` 配置格式/解析器（含 `parse_agent_configs`）；
  `[agents]` 只接受 directories/directories_mode。
- 路径 normalize-then-merge：main 相对 work_dir、agent 相对 preset dir，
  先绝对化再合并；tools.paths/skills.directories/hooks.paths 去重；
  `[[mcp.servers]]` 按 name 合并；unknown-key scoped schema fail-visible。

### Phase 4：子代理 invocation 与 always-on 命令层（0.50.0）

- 子代理能力底 = **定义池**（`SubAgentDeps.definition_pool`，嵌套层继承根定义池）；
  删除父视图 `parent_registry.clone()` 作为能力底；子代理能力来自自身
  effective config（global + 类型 `[tools.policy]`）。
- `subagent` 工具 invocation 参数改为 `only_tools` / `exclude_tools`（可选；
  缺省≠[]；只允许工具级；只收紧；不存储、不跨 resume、不改运行期）。
- 删除 granted / `_wrap_granted_checker` / `checkpoint.tools_grant` 的写入、
  读取与展示；`make_child_checker` 去掉 granted/force-ask，审批由子代理自身
  `permissions.toml` 规则（叠加父会话 effective mode）决定。
- always-on 命令层收口：`/tools` / `/notices` 与业务命令同属 scoped registry，
  不参与 `[tools.policy]`；`/tools` handler 只读当前 scoped registry。
- `/resume` 取消 subagent 专项分支，只校验预设存在且可作主代理（primary/all）；
  不恢复父 invocation 收窄。

### Phase 5：permission/config/examples 清理（0.50.0）

- `ToolDef.permission` 保留为**内核无状态字段**（产品正在阅读其语义；当前不
  承担审批覆盖），保留 clone/复制路径；内置/产品工具不写入审批覆盖。
- 删除 `[[mcp.servers]] tool_permissions` 的字段、解析、注册透传与 lazy
  激活复用；MCP 审批只走 `permissions.toml` 规则。
- 删除 `webfetch_mutate` 的 `permission` 声明。
- 根 `[tools]` 改为 unknown-key scoped schema：允许当前顶层键 + 动态
  `[tools.<tool>]` 子表；旧 `allow`/`deny`/`disabled_packages`/
  `tool_allowlist`/`tool_deny` 不在允许集合内，自然按未知键失败（不维护
  已删除键清单）。
- `[[mcp.servers]]` 未知键 fail-visible；examples/docs 同步。

### 后置修复 P1：model_calls section 级覆盖（0.50.0）

- `[model_calls]` 从整表 replace 改为 **section 级精准覆盖**：effective =
  全局副本 + agent 出现的每个 section 整体替换；未出现的 section 继承
  全局；空/缺省表继承全局；section 内未写字段走该 Spec 默认/会话继承。
- agent 级 `MODEL_CALL_KEYS` 补齐 handler 完整键集（含 `backend` /
  `uncertain_band` / `instructions`）；校验类型/枚举，未知键 fail-visible。
- start / `/agent` 切换 / 子代理均把**已合并**的 effective `[model_calls]`
  交给 `SystemModelCallService`；缺失 section 不再单独回读磁盘全局。
- `[prompts]` 覆盖语义不变（仍是整表 replace）。

### S3：子代理树（可见性/控制/审批/TreeScope）（0.50.0）

- 树可见性：每个 manager 只读自己的整棵子树；兄弟/无关分支不可见；root
  可见全树；`subagent_list` 新增 `view=flat|tree`（active/persistent 同一
  树口径，行含 parent/root/depth）。
- 控制：root 对孙代 `wait/status/cancel` 经直接父 manager 定位（不跨父
  直取）；`subagent_cancel` 支持 `subagent_id`（task_id 二选一）；
  `cancel_all` 树级联；非持久 subagent id 改为树级共享序列（跨层唯一）。
- ApprovalBroker（P-B）：root 单 pending/decision；子 permissions.toml 先
  决定 allow/ask/deny；ask 经 origin child port 登记，父默认 forward、不自动
  批准；root/父解析进 origin port 唯一终态（exactly-once）；timeout/cancel/
  父 close 收口子树；兄弟 pending 不可见；`sys_approval` 与 audit 记录
  root/origin/lineage。旧 manager `_pending_approvals` 双决策路径删除，
  `SubAgentApprovalService` 与 `ScopedApprovalPending` 双视图对齐。
- TreeScope/close：`close_all` 递归 close 子 manager（幂等）；子 scope
  closer 兜底；MCP teardown/background/journal/owner 进程/pending 收口。

### S4：/sessions 唯一会话命名空间（0.50.0）

- 移除独立 `/resume` 命令与 `--exec "/resume ..."` 旧形式；`cmd_resume`
  保留为内部实现，由 `/sessions resume` 分发。
- `/sessions` 子命令：`list|resume|show|rename|copy|delete`。
- `/sessions resume [main|subagent|all] [<id>] [--detach|--promote]`：
  第一位置必须是视图（无参报用法错误；无默认 main；无 id-first）；
  视图 + id 只做类型校验，不做后置过滤。
- `/sessions list` 默认 `main`；视图 `main|subagent|all` +
  `--limit/--tree/--flat`；`show` 只读（不切换/不重建/不改身份）。
- `--detach` 只断父子链（kind 不变）；`--promote` 只改
  `agent_kind=primary`；同一 session schema/索引写路径，无子代理专用恢复器。
- `--session <child>`：父活跃（同工作区 supervisor 心跳）⇒ 拒绝并提示
  `--detach`；父不活跃 ⇒ 统一恢复 + 根绑定；不静默 promote。
- supervisor 重启参数改为 canonical `/sessions resume all <id>`；
  `_RESUME_RE` 不再匹配 `/resume`。

### hot_reload / skills / D 系列收口（0.50.0）

- `hot_reload` 改为 always-on：`hot_reload_trigger`（auto|manual）/
  `hot_reload_sources_mode`（extend|replace）/ `hot_reload_sources`（tools|mcp）/
  `hot_reload_interval`；`extend+[]` = tools/mcp，`replace+[]` = 无源；
  旧 `hot_reload` / `hot_reload_mode` 与旧 source 名
  （skills/user_tools/agent/hooks）fail-visible。
- `tools` 源由 `ToolSourceManager` 聚合 user / active agent / channel roots；
  `mcp` 源由 `MCPManager.aggregate_configs` 聚合 global / active agent；
  静态内置包不纳入热重载；`hot_reload` 工具与 `/reload` 总是注册，无源返回
  `no sources`。
- skills 独立懒刷新（`SkillManager.refresh_if_changed`；`skill_*` / `/skills` /
  回合边界），不属于 hot_reload；hooks 不自动热重载，显式 `/new`、`/agent`、
  `/sessions resume`、`/cd` 或重启生效。
- D1 persistent 条目 id 跨 `/sessions resume` 稳定；D2/D3 用户输入/状态错误
  → `user_error`（exit 2），不中止 `--exec` batch；D4 `/revert-undo` 无参默认 1，
  非数字/负数/0 → `invalid_argument`；D5 `/workspace add` 缺省 = `ctx.work_dir`。
- examples/docs/help/capability manifest 同步；D6 保持观察结论（未改行为）。

### 发布前门禁（2026-12-02）

- L1：213/213 PASS（默认并发；runner 61.3s / wall 64.3s）。
- L2：213/213 PASS（`DACH_SLOW_CACHE=1`；runner 68.1s / wall 71.2s）；
  `stress_300 --turns 200` PASS（break=0；RSS peak 139.6MB）；
  `projection_bench_10k` PASS（median 13.54ms / p95 14.052ms）。
- L3：`stress_300 --turns 3000` PASS（break=0；RSS peak 48.4MB；
  slope 0.00275MB/turn）；`recovery_bench_3000` PASS（0.3284s；peak 7.18MB）。
- 发布候选尚未执行 package/Release/tag/push；等待用户授权。
  （release 前文案；实际已于同日内网发布，见段首状态注记。）

### 缓存纪元

| 项 | 0.49.0 | **0.50.0 候选** |
|---|---|---|
| 工具数 | 38 | **39** |
| `system_norm_sha256` | `c4e932604d07…` | **`c4e932604d074776…`** |
| `tools_sha256` | `b1f2ca932198…` | **`99590079af0e339d…`** |

## 0.49.0（2026-11-27 内网基线）

> 状态：**内部发布**（Forgejo；未公网、未 GitHub Release）。当前 `__version__`
> 为 0.49.0；本版为 0.48.1 之后开发批次的 minor 基线（CLI/config/命令/工作区
> 含破坏性调整）。0.50.0 继续工具策略完整升级。

### 主线

- goal 生命周期收敛为单一入口：命令、工具、`after_turn`、恢复 guard 共用
  `GoalLifecycle`；负预算统一拒绝；API 恢复前确定 session id 并独立执行重启
  保护；pack off 只清理当前派生投影，不改 EventLog/goal.json；成本从目标建立
  与唤醒基线派生；`TurnOutcome` 从既有 turn/tool 事件派生无进展。
- 命令面收敛为 grammar/parse/completion 单一契约：free_text、repeatable、
  父级 flag 后置、token 中间替换、已用 flag 过滤、`--file` token 目标、
  完整会话 id 与只读审批补全同源（recent:N 批量选择已移除）；
  workspace/sessions 相对路径共用 resolver；
  workspace 保持平铺并补齐当前子目录标记；Skills 引号、MCP 严格 restart 收口。
- workspace 信任收敛为精确根：子目录不继承；`/cd`、`/workspace use`、
  `--work-dir` 同判据；`--allow-workdir` 仅本次启动授权、不写配置；
  list/tree 只标记精确当前根。
- UI/补全/文档收口：workspace tree 消息数三态；remove 无空层名；
  sandbox/auth 统一 tokenizer；goal 空正文提示 flags；`/cd` 与
  `/workspace add` 路径补全支持 `/` 与 `\`；startup 增加 Effective request；
  config 同值/缺失/空段不产生备份；approval/热重载/索引文档修正。
- goal/persistent 语义收口：`/goal` 未知 flag 可见拒绝；0 预算显示
  “不限”；goal 投影标 `managed_by=goal:<id>`，persistent 默认拒绝删除
  托管项（`--force` 需显式警告）；done 清 lock；auto_continue 遇新输入/
  命令暂停且不自动恢复；persistent 空列表覆盖 checkpoint。
- 命令面 parser 只观察：raw/fragments/opaque/observation 单源；
  `[permissions].unobservable=continue|approval|deny` 由 approval 层裁决；
  visible deny 优先，工具边界不持第二策略。
- examples 当前模板/Guard 与 no-network/test workspace 隔离同步；feature tree、
  CONTRACT、扩展指南与当前 help 文档按现行命令面更新。

- F17/F28：命令面权威收尾与实际注册表/help/补全同源；工作区精确根信任、
  运行时命令/配置事实单源；删除旧 CLI/config/bootstrap flags，新增
  `config init|auth`、`--session` 与 InvocationPlan；task/exec 按 argv 顺序
  统一执行。F27 收尾 config_write timing、`[supervisor]` 注释示例与
  `--session + --supervise`/internal_error 验证。
- 当前批次含 CLI/config/命令/工作区破坏性调整：不保留旧 flags/alias/双源；
  旧测试产物不迁移，按当前契约 fail-visible 或重建。

### 已知限制

```text
RES-087：ask/plan 当前仍可见 process_start 等非只读工具，
未达到完全只读能力边界。0.49.0 作为历史基线接受该限制；
0.50.0 通过完整工具策略升级解决。不得宣称 ask/plan 已完全只读。
```

### 验证

```text
L1：209/209 PASS（77.5s，默认调度；wall 82.0s）
L2：stress_300 --turns 200 PASS（breaks=0，RSS peak 138.5MB，6.0s）；
    projection_bench_10k PASS（median 14.196ms，p95 15.05ms）
L3：stress_300 --turns 3000 PASS（breaks=0，RSS peak 46.8MB，
    slope 0.00215MB/turn，129.0s）；
    recovery_bench_3000 PASS（recovery 0.3292s，peak 7.18MB）
F2 定向：120 passed（15.03s）
文档/feature/dist 定向：通过
```

### 缓存纪元

| 项 | 0.49.0 实测（内网基线） |
|---|---|
| 工具数 | **38** |
| `system_norm_sha256` | **`c4e932604d074776…`** |
| `tools_sha256` | **`b1f2ca9321987afa…`** |

## 0.48.1（2026-11-22 内网补丁——公网 checker clone gate）

> 状态：**内部发布**（Forgejo；公网 HOLD，需单独授权）。
> 测试：沿用 0.48.0 的 L1/L2/L3 证据；B11/public 验证 L1 已通过；
> release commit 仅版本/CHANGELOG。

### 修复

- `public_snapshot_check` 在官方 URL 掩码前扫描 `git clone`，阻断
  官方 URL clone 绕过；`check(root)` 统一 resolve。
- `check_public_export` 增加 `clone_entry` P0 release 门禁；官方 URL
  仍只允许作为 prose/元数据，不作为 clone 豁免。
- 新增 official clone / `--depth 1` / 非官方 clone / relative root
  / public export clone 回归。

### 验证

```text
L1：207/207 PASS（沿用 0.48.0；B11 定向 7/7、public export 33/33）
L2/L3：沿用 0.48.0（REVIEW-417）
public：本地 staging P0/P1=0、P2=268、snapshot PASS、public suite 207/207
```

### 缓存纪元

| 项 | 0.48.1 实测 |
|---|---|
| 工具数 | **38** |
| `system_norm_sha256` | **`c4e932604d074776…`** |
| `tools_sha256` | **`e8e5452eb7cfd7af…`** |

## 0.48.0（2026-11-22 内网发布——工具包策略、结构化成本与内部收尾）

> 状态：**内部发布**（Forgejo；公网 HOLD，需单独授权）。
> 测试：L1 207/207、L2 200 轮 + projection PASS、L3 stress 3000 +
> recovery 3000 PASS；发布执行仅版本/CHANGELOG diff。

### 主线

- 工具包准入统一为 PackageRef + PackageAdmissionPlan：builtin/product/user/
  agent/channel 共用一套禁用、替换、失败传播与 catalog 语义；
  `/tools`、`/config list packages`、`config_info packages/tools` 显示
  category/source/status/config_requires；PackageRef 补全使用 canonical 语法。
- 成本进入结构化 schema=2：step 级 CostEntry/TurnCost、`done.cost`、
  `TurnResult.usage/cost`、`cost_report`；顶层 `turn_costs` 删除，旧 schema
  所有入口 fail-visible；CostEntry 与 pricing estimate 共用 token 拆分；
  terminal tool_call、父子 child 成本、model_calls 独立 bucket 与
  partial/diagnostics 收口。
- 父成本视图只读派生：legacy/缺 structured/异常 child 标 partial/unknown，
  多 unit 不隐式相加，空 own 视为已知空；`/cost` 不把未知伪装成完整 0。
- auth 增加 reauth/reconfigure 与当前 target/配置层语义；init local 在 user
  唯一来源时交互确认或显式 `--allow-shadow`，auth 不创建配置层。
- approval 运行期模式切换读取当前配置，不再冻结装配快照；包注册失败、
  channel registry/catalog 事务、agent catalog 清理、auth provider 形状
  与 PackageFilter alias 边界均 fail-visible。
- examples/config 与 examples/dev 同步当前 PackageRef、成本、auth 与 MCP
  root 语义；配置历史统一放在 HISTORY.md。

### 破坏性变更

- 旧 cost_data schema=1、顶层 turn_costs 与旧恢复入口不再加载。
- 非法 PackageRef 只跳过单包并可见提示，不再猜测 `agent:unknown`。
- manual 模式不再被配置 reviewer 接管；`--provider` 仅与 `--auth` 搭配。
- init local 不再静默遮蔽 user；auth local 不自动创建配置层。

### 验证

```text
L1：207/207 PASS（61.4s）
L2：DACH_SLOW_CACHE=1 200 轮 PASS（8.2s）
    projection median 14.224ms / p95 26.957ms
L3：stress 3000 PASS（94.6s；breaks=0；RSS 46.7MB；slope 0.00205）
    recovery 3000 PASS（0.3359s / 7.18MB）
```

### 缓存纪元

| 项 | 0.48.0 实测 |
|---|---|
| 工具数 | **38** |
| `system_norm_sha256` | **`c4e932604d074776…`** |
| `tools_sha256` | **`e8e5452eb7cfd7af…`** |

## 0.47.0（2026-11-20 内网发布——资源级权限与配置事实收口）

> 状态：**内部发布**（Forgejo；公网 HOLD，需单独授权）。
> 测试：L1 206/206、L2 206/206、L3 stress 3000 + recovery 3000；投影门禁 PASS。

### 主线

- 权限内核改为**资源级裁决**：每个 Resource 独立匹配；同资源 `deny > allow`；
  跨资源 `deny > ask > allow`；删除全局 last-match 与跨资源 allow 覆盖。
- 默认危险设备 pack 改为 action=`*` 的显式设备族 deny，覆盖
  shell/process/file_write/file_edit；安全目标不生成 deny，无 allow 例外。
- 路径授权分析支持 `base_dir`：`//`、`.`、`..` 与相对 redirect 按实际
  work_dir 归一；无 base 的相对路径 fail-visible（ask/可见拒绝）。
- `config_info` 当前事实收口：active section 优先、跨行数组解析、重复键/
  伪键过滤、`[[mcp.servers]]` 片段、active permissions rules、字段级示例；
  删除旧权限模型说明。
- 配置示例当前事实与 HISTORY 分离；HISTORY 补 2026-11-17
  media/ignore_files/mode-only 变更，移除内部工单 ID。
- `ConfigManager` 对 global/profiles/runtime/permissions.local/旧 mode 字段
  fail-visible（写前拒绝，不返回 verified=True）。
- `[tools.persistent].total_max_tokens` 接入 limits 构建并实际生效。
- `docs/extending.md` / `ARCHITECTURE.md` / `orch/approval.py` 当前权限文档同步。
- 公开准备：README 快照 provenance、身份字符串清理、public checker/CI 接线；
  未执行公网 push/tag/Release。

### 破坏性变更

- 权限规则不再有跨资源 last-match；同一资源的 deny 不能被后置 allow 覆盖。
- 默认示例不再 active 授予 `shell_execute cmd:git status*`。
- 旧权限配置节/字段继续 fail-visible（无兼容读取）。
- `[agent]/[agents]` 当前字段归属与 `config_info` 当前答案修正。

### 验证

```text
L1：206/206 PASS（61.2s）
L2：206/206 PASS（60.0s）
L3：stress 3000 PASS（breaks=0；RSS 46.7MB；slope 0.0021）
    recovery 3000 PASS（0.3306s / 7.18MB）
投影：median 15.155ms / p95 26.414ms
0.47 wheel：manifest / import / CLI smoke PASS
```

### 缓存纪元

| 项 | 0.47.0 实测 |
|---|---|
| 工具数 | **38** |
| `system_norm_sha256` | **`c4e932604d074776…`** |
| `tools_sha256` | **`e8e5452eb7cfd7af…`** |

0.46.0 历史段/ tag 保持已发布原样。

## 0.46.0（2026-11-16 发布——system/user 提示词职责与 AGENTS 生命周期）

> 状态：破坏性发布（Forgejo；PyPI 不发布）。
> L1/L2 门禁通过；L3 不适用。

### 主线

- 删除 `prompt_mode` system|user 身份双态；identity 固定写入 system；
  旧 user/auto 配置、checkpoint、CLI 全部 fail-visible；
- system 仅保留 identity/environment/shell_notes/recommended_tools/
  tool_guidance；AGENTS/memory/global_rules 迁移 workspace context
  user 通道；
- AGENTS 候选（含启动时不存在）监视；changed/deleted/added 合并为
  轻量 user reminder，不重写 system；resume snapshot 对比；
- 新增 `examples/config/channel.example.toml` 渠道 manifest 字段参考；
- examples README 明确产品/平台公共面边界与
  `tool.example`/`code_index` 角色。

### 破坏性变更

- `prompt_mode` 身份双态删除（旧 user/auto 不可恢复）；
- system section 不再接受 `instructions`/`memory`/`global_rules`；
- AGENTS 不再进入 system identity。

### 验证

- L1：197/197；L2：197/197（200 轮）；10k PASS；
- 两档 wheel 0.46.0；dist manifest PASS；
- conda base / deeparche 远程安装 0.46.0。

### 缓存纪元

| 项 | 0.46.0 实测 |
|---|---|
| 工具数 | **38** |
| `system_norm_sha256` | **`c4e932604d074776…`** |
| `tools_sha256` | **`7075d36a37f2bd5d…`** |

0.45.9 历史段保持不变。

## 0.45.9（2026-11-15 发布——配置兼容收尾/toolshed 迁移/examples 修复）

> 状态：破坏性发布（Forgejo；PyPI 不发布）。
> L1/L2 门禁通过；L3 不适用。

### 主线

- toolshed 测试资产迁入 package `tests/support/cache_p0/` 与
  `tests/conditional/`（test-only）；
- 删除 `[approval.reviewer]` 兼容读取——旧键出现即 fail-visible
  （迁移到 `[model_calls.reviewer]`）；
- 删除全局 `[prompts].summary_prompt`——旧键出现即 fail-visible
  （agent 级 `[behavior].summary_prompt` 保留）；
- examples 删除历史 `sys.path` 兜底；默认 Windows 控制台 `errors=replace`；
  模型注释按供应商事实校正（配置值不变）；
- docs/knowledge 0.45.8 freshness 收尾。

### 破坏性变更

- `[approval.reviewer]` 不再读取（fail-visible）；
- 全局 `[prompts].summary_prompt` 不再读取（fail-visible）。

### 验证

- L1：196/196；
- L2：196/196（`DACH_SLOW_CACHE=1`；200 轮）；
- `projection_bench_10k`：通过 50/80ms；
- 两档 wheel 0.45.9，`check_dist_manifest` 通过；
- conda base / deeparche 远程安装 0.45.9。

### 缓存纪元

| 项 | 0.45.9 实测 |
|---|---|
| 工具数 | **38** |
| `system_norm_sha256` | **`c4e932604d074776…`** |
| `tools_sha256` | **`7075d36a37f2bd5d…`** |

0.45.8 历史段保持不变。

## 0.45.8（2026-11-15 发布——提示词身份/agent 过渡收敛）

> 状态：语义收敛/破坏性发布（Forgejo；PyPI 不发布）。
> L1/L2 门禁通过；L3 不适用。

### 主线

- `SystemPromptSpec` 固定 section/order；`ContextManager` 单 system owner；
  `Session` 只读投影；
- 删除 auto；默认 system；user 仅短锚点；
- `/agent` 切换/hot reload 应用 identity 位置矩阵与目标 order；
- `/persistent` 会话级 list/show/add/update/drop；
- 删除 `clone_with_system`；toolshed C2 迁移到 `apply_system_spec`；
- examples/docs 两态同步。

### 破坏性变更

- `prompt_mode` auto 删除；旧 auto checkpoint/无 spec 旧会话拒绝恢复；
- `clone_with_system` 公共 API 删除。

### 验证

- L1：196/196；
- L2：196/196（`DACH_SLOW_CACHE=1`；200 轮）；
- `projection_bench_10k`：通过 50/80ms；
- 两档 wheel，`check_dist_manifest` 通过；
- conda base / deeparche 本地冒烟 0.45.8。

### 缓存纪元

| 项 | 0.45.8 实测 |
|---|---|
| 工具数 | **38** |
| `system_norm_sha256` | **`c4e932604d074776…`** |
| `tools_sha256` | **`7075d36a37f2bd5d…`** |

0.45.7 历史段保持不变。

## 0.45.7（2026-11-15 发布——取消清理/缓存纪元口径）

> 状态：补丁发布（Forgejo；PyPI 不发布）。L1/L2 门禁通过；L3 不适用。

### 主线

- `orch/stream.py` 回合收口统一消费公共 `is_cancelled`；
- 删除 `ensure_tool_pairing`，序列化出口保持 `assert_tool_pairing`；
- `check_cache_epoch` 固定 canonical `recommended_tools`，不再读取主机 PATH；
- 无 API / Channel / Host 领域变更。

### 验证

- L1：196/196；
- L2：196/196（`DACH_SLOW_CACHE=1`；200 轮）；
- `projection_bench_10k`：通过 50/80ms；
- 两档 wheel，`check_dist_manifest` 通过；
- conda base / deeparche 本地安装 0.45.7 验证。

### 缓存纪元

| 项 | 0.45.7 实测 |
|---|---|
| 工具数 | **38** |
| `system_norm_sha256` | **`c4e932604d074776…`** |
| `tools_sha256` | **`7075d36a37f2bd5d…`** |

canonical 口径固定为 rg/fd/jq/git 四项齐全的 `recommended_tools` 文本；
`check_cache_epoch` 显式注入该文本，不再读取主机 PATH。
0.45.6 的 `a114…` 与半修复快照 `94b…` 均为历史，不改。

## 0.45.6（2026-11-14 发布——内核异常/事务/原子化收口）

> 状态：补丁发布（Forgejo；PyPI 不发布）。L1/L2 门禁通过；L3 不适用。

### 主线

- **TurnToken / TurnTransaction / ToolAttempt**：回合与工具生命周期单路化；
- `done/cancel/fail/consumer` 显式终态，`fail -> token.cancel`；
- **provider error**：auth/quota/context_overflow/transport/unknown +
  retryable + sanitized + durable + fail-closed；
- **journal**：截断/半写/重启恢复；
- **AgentLoop** 不可重入 fail-fast；`TurnCoordinator`；
- **sys_session_state** durable；
- **background** late/done/resume；manager N=3 concurrent cancel；
- 无 API/Channel/Host 领域变更。

### 验证

- L1：196/196；
- L2：196/196（`DACH_SLOW_CACHE=1`；200 轮）；
- `projection_bench_10k`：通过 50/80ms；
- `recovery_bench_3000`：0.33s / 7.16MB；
- 两档 wheel，`check_dist_manifest` 通过。

### 缓存纪元

| 项 | 0.45.6 实测 |
|---|---|
| 工具数 | **38** |
| `system_norm_sha256` | **`a114bd355ca974ce…`** |
| `tools_sha256` | **`7075d36a37f2bd5d…`** |

## 0.45.5（2026-11-14 发布——回合事务单路化）

> 状态：补丁发布（Forgejo；PyPI 不发布）。L1/L2 门禁通过；L3 不适用。

### 主线

- **工具批次单路事务**：`ToolBatchIndex` 单扫描；`BatchView.state`
  由 facts 纯派生；clean 多批次 resume 修复；
- **终止收口**：`close_turn` 统一正常/取消/异常/GeneratorExit；
  `late / duplicate / unknown / orphan / cross-batch` 全部由 recovery 处理；
- **写事务**：`append_many` 单次 journal 提交；close 失败 degraded；
- **会话串行**：`TurnCoordinator` 同 session 串行，interrupt 等待 cleanup；
- **resume**：build 前 `recover_interrupted_turn()`；
- 无 API/Channel/Host 领域变更。

### 验证

- L1：196/196；
- L2：196/196（`DACH_SLOW_CACHE=1`；200 轮 `prefix_breaks=0`）；
- `projection_bench_10k`：通过 50/80ms 门；
- 两档 wheel 构建，`check_dist_manifest` 通过。

### 缓存纪元

| 项 | 0.45.5 实测 |
|---|---|
| 工具数 | **38** |
| `system_norm_sha256` | **`a114bd355ca974ce…`** |
| `tools_sha256` | **`7075d36a37f2bd5d…`** |

## 0.45.4（2026-11-14 发布——命令面一致性收尾）

> 状态：补丁发布（Forgejo 版本包；PyPI 不发布）。L1/L2 门禁通过；L3 不适用。

### 主线

- **`/sandbox` 命令面**：`SANDBOX_MODES` 统一到 `core/sandbox.py`；
  `/sandbox` 收敛为 `status | mode <mode>`；`--sandbox`/help/补全共用单一模式集；
- **运行期切换**：`/sandbox mode` 写回 `[sandbox].mode`（备份 + 回读）；
  `verified=False`、写后异常、rebind 异常/`ok=False` 回滚原值；
  CLI/服务面从 master 重建工具视图，失败恢复 master 快照与旧视图引用；
- **`/approval presenter`**：补齐 `presenter auto|local|bus|status|config` 补全；
- **示例资产**：新增 `free` 成本预设；Playwright MCP 增加服务器无图形环境
  `--headless --isolated` 说明；
- 无 API/Channel/Host 领域变更。

### 验证

- L1：196/196；
- L2：196/196（`DACH_SLOW_CACHE=1`；200 轮 `prefix_breaks=0`）；
- `projection_bench_10k`：通过 50/80ms 门；
- 两档 wheel 构建，`check_dist_manifest` 通过。

### 缓存纪元

| 项 | 0.45.3 声明 | **0.45.4 实测** |
|---|---|---|
| 工具数 | 38 | **38** |
| `system_norm_sha256` | `a114bd355ca974ce…` | **`a114bd355ca974ce…`** |
| `tools_sha256` | `7075d36a37f2bd5d…` | **`7075d36a37f2bd5d…`** |

## 0.45.3（2026-11-13 发布——快照启动边界收尾）

> 状态：补丁发布（Forgejo 版本包；PyPI 不发布）。L1/L2 门禁通过；L3 不适用。

### 主线

- **快照启动边界**：`SnapshotSettings` 新增 `max_files`/`max_total_bytes`/
  `stage_timeout_s`/`on_failure`（0=不限、默认 skip）；`baseline()` 预算预检
  先于任何 git 写；`SnapshotBaseline(active|unavailable)` 显式状态；失败默认
  降级（启动警告 + `/checkpoint` `/revert` 明确不可用），`on_failure="fail"`
  以领域化错误中止；
- **索引事务与应用锁**：写操作使用唯一 `GIT_INDEX_FILE`（baseline 空索引、
  checkpoint 复制共享索引），成功原子替换、失败清理；`snapshot/.lock`
  有界等待；死 pid / 损坏超龄的 `.lock` 自动隔离为 `.lock.stale.<ts>`
  （活跃锁不盲删）；残留 `index.lock` 隔离不盲删；`stage_timeout_s`
  传给 add/rm/commit；Windows 存活判定使用
  `OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION)` + `GetExitCodeProcess`
  （显式 HANDLE 类型；access denied / 查询失败视为存活，不向目标进程发信号）；
- 无 API/Channel/Host 领域变更（0.45.2 发布后无相关变更）。

### 验证

- L1：196/196，runner 64.4s / wall 68.1s；
- L2：196/196，runner 63.7s / wall 67.8s（`DACH_SLOW_CACHE=1`；200 轮 `prefix_breaks=0`）；
- `projection_bench_10k`：median 11.587ms / p95 23.423ms（通过 50/80ms 门）；
- 两档 wheel 构建，`check_dist_manifest` 通过；本机安装预检见随版报告。

### 缓存纪元

| 项 | 0.45.2 声明 | **0.45.3 实测** |
|---|---|---|
| 工具数 | 38 | **38** |
| `system_norm_sha256` | `c4e932604d074776e340bb8643a0f6424c6048a2400dd67af24bbd3c6325965a` | **`a114bd355ca974cedcd55c6d301a400f2e7513da7363ec5c6ebbd0d7bf5ed555`** |
| `tools_sha256` | `7075d36a37f2bd5dbab1c7912ee8120f28d7e70a044c993703d23154bbfc9c18` | **`7075d36a37f2bd5dbab1c7912ee8120f28d7e70a044c993703d23154bbfc9c18`** |

## 0.45.2（2026-11-13 发布——工具体系统一）

> 状态：补丁发布（Forgejo 版本包；PyPI 不发布）。L1/L2 门禁通过；L3 不适用。

### 主线

- **工具参数校验**：`ToolRegistry.execute` 在唯一执行边界校验 schema
  `required`——缺参返回结构化 `TOOL_INVALID_ARGS`（含参数名/描述，不含
  内部函数名与裸 TypeError）；process 工具同样覆盖；
- **分页边界统一**：`file_glob`/`file_grep`/`file_read`（目录）/`recall`/
  `subagent_list`/`subagent_session`/`model_info`/`tools_audit`/
  `code_index query`/`todo list` 支持 `offset`（默认页大小经 ToolLimits：
  model_info=200、todo=200、goal=200；既有值不缩小）；file_* 不伪造 total；
  `file_glob`/`file_grep` 改为**稳定候选顺序后分页**（页间无重无漏）；
  `model_info` JSONL 分页追加独立 `_page` 元数据行，`top=0` 保留为不限；
- **CLI 结果关联**：append-only 结果行补工具名（`└ name | ok | N lines`），
  不重排事件、不改 EventLog；
- 无 API/Channel/Host 领域变更。

### 验证

- L1：196/196，runner 69.6s / wall 73.3s；
- L2：196/196，wall 77.3s（`DACH_SLOW_CACHE=1`；200 轮 `prefix_breaks=0`）；
- `projection_bench_10k`：median 12.131ms / p95 28.66ms（通过 50/80ms 门）；
- 两档 wheel 构建，`check_dist_manifest` 通过；本机安装预检见随版报告。

### 缓存纪元

| 项 | 0.45.1 声明 | **0.45.2 实测** |
|---|---|---|
| 工具数 | 38 | **38** |
| `system_norm_sha256` | `c4e932604d074776e340bb8643a0f6424c6048a2400dd67af24bbd3c6325965a` | **`c4e932604d074776e340bb8643a0f6424c6048a2400dd67af24bbd3c6325965a`** |
| `tools_sha256` | `e02460e93ca40eea03e92b62298f3b695a3938427b089512b17634f57dc6a400` | **`7075d36a37f2bd5dbab1c7912ee8120f28d7e70a044c993703d23154bbfc9c18`** |

## 0.45.1（2026-11-13 发布——模型展示与示例收尾）

> 状态：补丁发布（Forgejo 版本包；PyPI 不发布）。L1/L2 门禁通过；L3 不适用。

### 主线

- **模型能力展示**：`/config`、`/model` `/provider`、`/resume`、启动台统一由
  `ModelDescriptor` 投影——声明 `modalities` 完整保留；协议只改变逐模态状态
  （available/blocked/unknown，展示标记仅 `（协议阻断）`/`（协议未知）`）；
  `video_fps`/`video_resolution`/`sampling`（含 stop/extra 键名）等配置值
  不因协议阻断隐藏；`/config` detail 在配置 name 与 profile/wire 不同时
  展示模型名称（display_name，不展示 aliases）；
- **model_info 接入 ModelDescriptor**：`build_model_catalog` 的 caps 与展示面
  同源（`modality_statuses`/`protocol_modalities`/声明 modalities）；
- **examples 审计修复**：配置示例 CLI 路径改为
  `python -m deeparche.product.cli.main`；`quickstart_api` 命令桥注入
  `toml_config`（`/config` 读取真实模型声明）；README 补齐工具示例；
- **platform wheel CHANGELOG 与 source 一致性修复**；
- 无 API/Channel/Host 领域变更。

### 验证

- L1：196/196，runner 65.7s / wall 69.3s；
- L2：196/196，runner 65.2s / wall 68.9s（`DACH_SLOW_CACHE=1`；200 轮 `prefix_breaks=0`）；
- `projection_bench_10k`：median 12.315ms / p95 26.114ms（通过 50/80ms 门）；
- 两档 wheel 构建，`check_dist_manifest` 通过；本机安装预检见随版报告。

### 缓存纪元

| 项 | 0.45.0 声明 | **0.45.1 实测** |
|---|---|---|
| 工具数 | 38 | **38** |
| `system_norm_sha256` | `c4e932604d074776e340bb8643a0f6424c6048a2400dd67af24bbd3c6325965a` | **`c4e932604d074776e340bb8643a0f6424c6048a2400dd67af24bbd3c6325965a`** |
| `tools_sha256` | `e02460e93ca40eea03e92b62298f3b695a3938427b089512b17634f57dc6a400` | **`e02460e93ca40eea03e92b62298f3b695a3938427b089512b17634f57dc6a400`** |

## 0.45.0（2026-11-13 发布——渠道 packs 与运行时装配事务）

> 状态：功能发布（Forgejo 版本包；PyPI 不发布）。L1/L2/L3 门禁通过。

### 主线

- **渠道 packs 与外部目录注册**：渠道扩展契约迁至 `product/channels/`，
  渠道以 packs 包形式发现与注册，产品层不再预设 WebUI 渠道；CLI
  `--channel` 按注册表动态提供；
- **渠道作用域工具**：channel-scoped tools 与 external channel tools
  接入工具面，`/cd` 重装配后自动重投影；
- **ProductRuntime 装配事务**：工作区装配事务化，重建生命周期经
  `rebuilt` 报告；收紧重装配发布顺序与旧资源释放；
- **product/host 组合根**：渠道宿主组合根迁入 `product.host`，
  宿主职责与产品编排分离；
- **渠道宿主生命周期**：统一 Ctrl+C 处理与 UI shutdown（停止服务入口），
  抑制客户端断连噪声并修正流式刷新；
- **webui-test 归档**：大号 CLI 验证渠道归档至 `code/archived/webui_test`，
  不进入发行 wheel；`dist.toml` 无 release 排除项。

### 验证

- L1：194/194，runner 49.1s / wall 51.5s；
- L2：194/194，runner 67.6s / wall 71.5s（`DACH_SLOW_CACHE=1`；
  200 轮 `prefix_breaks=0`）；
- `projection_bench_10k`：median 11.938ms / p95 25.067ms（通过 50/80ms 门）；
- L3：3000 轮，`prefix_breaks=0`，RSS peak 202.0MB，
  slope 0.05445MB/turn，max_window 0.0564（阈值 0.06）；
- 两档 wheel（`deeparche-platform` 1,067,445 B / `deeparche` 773,477 B）构建，
  `check_dist_manifest` 通过且不含 webui-test/归档内容；
- `conda deeparche` 干净安装 0.45.0，CLI/version/import 验证通过。

### 缓存纪元

| 项 | 0.44.11 声明 | **0.45.0 实测** |
|---|---|---|
| 工具数 | 38 | **38** |
| `system_norm_sha256` | `c4e932604d074776e340bb8643a0f6424c6048a2400dd67af24bbd3c6325965a` | **`c4e932604d074776e340bb8643a0f6424c6048a2400dd67af24bbd3c6325965a`** |
| `tools_sha256` | `e02460e93ca40eea03e92b62298f3b695a3938427b089512b17634f57dc6a400` | **`e02460e93ca40eea03e92b62298f3b695a3938427b089512b17634f57dc6a400`** |

## 0.44.11（2026-11-09 发布——FAISS sidecar 中文字节序列化修复）

> 状态：补丁发布（Forgejo 版本包；PyPI 不发布）。L1/L2 门禁通过；L3 不适用。

### 修复

- FAISS sidecar 改用 `faiss.serialize_index` / `faiss.deserialize_index`
  的字节序列化，不再把路径交给 faiss C++；
- 修复中文工作区路径下 FAISS sidecar 无法创建/读取；
- 保留旧 `faiss.write_index` sidecar 兼容；
- 保留精确查询回退、长度/SHA/模型/端点/count/dim 校验与原子提交；
- 不改变 manifest format、embedding/扫描/切块/查询语义。

### 验证

- L1：193/193，72.6s；
- L2：193/193，69.5s（`DACH_SLOW_CACHE=1`；200 轮 `prefix_breaks=0`）；
- `projection_bench_10k`：median 12.789ms / p95 29.497ms（通过 50/80ms 门）；
- 中文路径 FAISS sidecar 可写可读，旧 sidecar 可读。

### 缓存纪元

| 项 | 0.44.10 声明 | **0.44.11 实测** |
|---|---|---|
| 工具数 | 38 | **38** |
| `system_norm_sha256` | `c4e932604d074776e340bb8643a0f6424c6048a2400dd67af24bbd3c6325965a` | **`c4e932604d074776e340bb8643a0f6424c6048a2400dd67af24bbd3c6325965a`** |
| `tools_sha256` | `e02460e93ca40eea03e92b62298f3b695a3938427b089512b17634f57dc6a400` | **`e02460e93ca40eea03e92b62298f3b695a3938427b089512b17634f57dc6a400`** |

## 0.44.10（2026-11-09 发布——ToolHost IPC UTF-8 字节协议修复）

> 状态：补丁发布（Forgejo 版本包；PyPI 不发布）。L1/L2 门禁通过；L3 不适用。

### 修复

- ToolHost 进程 IPC 改为 **UTF-8 JSON Lines 字节协议**：worker 使用
  `sys.stdin.buffer` / `sys.stdout.buffer`，host 使用共享 codec；
- 修复 `code_index status` / `index` / `query` 的
  `process stdout 非 UTF-8`；
- 修复中文 stdin 参数在 Windows GBK 管道下的解码失败；
- 不改变 code_index 业务语义/配置；
- 不做 GBK/latin-1/replace 编码自动回退。

### 验证

- L1：193/193，65.4s；
- L2：193/193，65.0s（`DACH_SLOW_CACHE=1`；200 轮 `prefix_breaks=0`）；
- `projection_bench_10k`：median 11.955ms / p95 28.869ms（通过 50/80ms 门）；
- GBK 环境中文 stdin/stdout 与 `code_index status` 实测通过。

### 缓存纪元

| 项 | 0.44.9 声明 | **0.44.10 实测** |
|---|---|---|
| 工具数 | 38 | **38** |
| `system_norm_sha256` | `c4e932604d074776e340bb8643a0f6424c6048a2400dd67af24bbd3c6325965a` | **`c4e932604d074776e340bb8643a0f6424c6048a2400dd67af24bbd3c6325965a`** |
| `tools_sha256` | `e02460e93ca40eea03e92b62298f3b695a3938427b089512b17634f57dc6a400` | **`e02460e93ca40eea03e92b62298f3b695a3938427b089512b17634f57dc6a400`** |

## 0.44.9（2026-11-08 发布——内部基线：职责归位 / 边界守卫 / 命令宿主）

> 状态：内部基线发布（Forgejo 版本包；PyPI 不发布）。L1/L2 门禁通过；L3 不适用。

### 主线

- **职责归位链收尾**：T5/T6 边界守卫、CLI import allowlist 与 Tier2 契约收口；
- **CLI 通用启动/提示词能力上提**：`ProductRuntime` 支持 `agent` /
  `prompt_mode` / `extra_dirs`；CLI 不再预解析派生提示词字段；
- **approval C + B/D + 组合审计**：`approval_pending` 服务化、API 结构化审批、
  同一 `request_id` 单条业务审计；
- **Tier2 / import 边界守卫**：Tier2 三符号统一导出；CLI 新增 A 类 orch
  import 受 display allowlist 约束，B/D 拒绝；CLI→product.api 允许增长；
- **T6a 命令宿主契约**：`dispatch_command` 导出与 Tier2 文档；CLI 同步异常
  不再误报为命令失败；audit 写失败 warn 不阻断；
- **T6b Tier2/auth/环境边界**：`ProductSessionAssembler` 支持策略、auth
  section writer 例外、发布前 TTY/ACL 人工演练提醒；CLI 会话路径统一
  `sessions_dir`。

### 已知限制

- 渠道化尚未实现；
- L-23 backups retention 暂缓。

### 验证

- L1：193/193，66.6s；
- L2：193/193，63.7s（`DACH_SLOW_CACHE=1`；200 轮 `prefix_breaks=0`）；
- `projection_bench_10k`：median 11.734ms / p95 23.499ms（通过 50/80ms 门）。

### 缓存纪元

| 项 | 0.44.8 声明 | **0.44.9 实测** |
|---|---|---|
| 工具数 | 38 | **38** |
| `system_norm_sha256` | `c4e932604d074776e340bb8643a0f6424c6048a2400dd67af24bbd3c6325965a` | **`c4e932604d074776e340bb8643a0f6424c6048a2400dd67af24bbd3c6325965a`** |
| `tools_sha256` | `e02460e93ca40eea03e92b62298f3b695a3938427b089512b17634f57dc6a400` | **`e02460e93ca40eea03e92b62298f3b695a3938427b089512b17634f57dc6a400`** |

## 0.44.8（2026-11-06 发布——Bootstrap / 飞书 UX / 配置写入）

> 状态：正式发布（Forgejo 版本包；PyPI 不发布）。L1/L2 门禁通过；L3 不适用。

### 主线

- **统一 target**：`--init` / `--auth` 共用 `--target local|user`；删除
  `--auth-target`（旧参数可见拒绝，不静默回退）；
- **target resolver**：有现有来源时写入必须同层；显式层被遮蔽 → 可见拒绝；
  两层都有 → local 生效并提示 user 被遮蔽；无配置 → 交互询问，非交互报错；
- **初始化命令**：`deeparche --init` 复用包内示例资产复制逻辑，不覆盖已有
  文件、不写 `.env`、不读密钥、不装配会话；
- **命令层级**：删除 `/config init`；`/config` 只保留
  show/get/set/unset/list/backups/restore；
- **首次引导**：无配置时 target → init → auth，成功后只在 CLI 打印
  `config_info` / `/config` / `workspace_scaffold` 指针（不进模型上下文/EventLog）；
- **能力提示词**：`config_info` 明确只读/何时使用/何时不要使用，生成指引改为
  `deeparche --init`；`workspace_scaffold` 明确仅在显式建工作区时调用、默认
  不覆盖、不安装依赖/不运行测试/不改全局配置；MANUAL 与 extending 同步边界；
- **workspace_scaffold 路径收尾**：`register(work_dir)` 捕获装配期目录，
  `path` 缺省/相对路径均锚定 `work_dir`（不再使用 cwd）；显式 `path` 覆盖，
  父路径必须存在；模式/覆盖语义不变；
- **飞书配对/target 可解释性**：群聊配对提示 @ 本机器人并给出“通常/若”说明，
  私聊提示不含 @；`feishu_targets` status 显示 `ready` / `missing FEISHU_*` /
  `missing id`，缺失 env 的发送错误直接报变量名（不回显 raw ID/secret）；
- **飞书补全/首个默认**：CLI target 补全改为同源 TOML 只读投影（mtime+size
  缓存，不重新装配）；首个 target 在 `0→1` 且 `default_target` 为空时与
  target 同事务写入默认，支持 `--no-default`；第二个 target 不自动默认；
- **补全投影解析失败回退**：`load_toml` 增加 keyword-only
  `raise_on_error`（默认行为不变）；投影严格读取非法 TOML 时不缓存空列表、
  回退装配期旧快照，合法空配置仍返回 `[]`；
- **生成文档截断收尾**：内置工具描述显示上限 80→200，超长带省略号；`feishu_send_media` 完整显示“不接受 URL”；命令/模块 docstring 的 80 字策略不变。

- **视频封面可选**：`feishu_send_media` 增加 `cover_path`（仅 video、work_dir 内本地图片、max_image 限制）；先上传 image 得到 image_key，再发 media（file_key + image_key）；封面失败零 caption/video，未给 cover_path 保持 file_key-only；不自动抽帧/不伪造。

- **配置写入 mode/backup 基础（Phase 1）**：`atomic_write_text` 支持
  `new_mode` / `preserve_mode`（新文件默认 0644，已有文件默认保留）；
  `upsert_toml_keys` 透传；`ConfigManager` set/unset/restore 保留 mode，
  新增 `write_sections`（先备份、单次写、可选回读）；POSIX 备份目录
  0700（best-effort），备份文件继承源 mode；
- **配置写入 Phase 2**：新增 `env.write_env_text`（新建 `.env` 0600、已有
  preserve）；auth `.env`/TOML 改走原子写，TOML 追加前备份；pairing `.env`
  与 target/default TOML 统一走 env 助手 / `ConfigManager.write_sections`
  （新建 0600、已有 preserve、改前备份）；`/config` 新建 deeparche 0600、
  permissions 0644；
- **配置写入 Phase 3**：approval/webui/workspaces 统一走
  `ConfigManager.write_sections`（改前备份、deeparche 0600 / permissions
  0644、已有 preserve）；init/scaffold 生成 deeparche 0600、普通模板 0644；
  scaffold 覆盖配置前备份；agent-new 生成 0644 且覆盖 agent.toml 前备份；
- **配置写入 Phase 4**：新增 product 源码 AST 守卫（配置 token + 配置写者
  符号动态识别 + 带 reason 的允许清单 + 合成 static/dynamic bad/good 自证）；
  cheap 预筛 + 单次 AST parse，扫描目标 <1s；输出 `[FACT]` / `[CANDIDATE]` /
  `[ALLOWED]` 三档分诊，未审阅候选交审阅者裁定；文档补齐 mode/backup/POSIX
  0700/Windows best-effort/webui_prefs 边界/未来私有文件路径。

### 缓存纪元

| 项 | 0.44.7 | **0.44.8 实测** |
|---|---|---|
| 工具数 | 38 | **38** |
| `system_norm_sha256` | `c4e932604d074776…` | **`c4e932604d074776e340bb8643a0f6424c6048a2400dd67af24bbd3c6325965a`** |
| `tools_sha256` | `99fc9b2662ad8221…` | **`e02460e93ca40eea03e92b62298f3b695a3938427b089512b17634f57dc6a400`** |

### 验证

- L1：192/192，51.4s；
- L2：192/192（`DACH_SLOW_CACHE=1`，200 轮），51.0s；
- 10k：project median 11.820ms / p95 22.944ms（passed）；
- L3：未运行（本版本不适用）。

## 0.44.7（2026-11-02 发布——飞书媒体分类型上限）

> 状态：正式发布（Forgejo 版本包；PyPI 不发布）。L1/L2 门禁通过；L3 不适用。

### 主线

- **分类型上限**：`max_file_bytes`（30MB）/ `max_image_bytes`（10MB）/
  `max_opus_bytes`（30MB）/ `max_video_bytes`（30MB）替换单一
  `max_media_bytes`；
- **平台对齐**：`im/v1/files` ≤30MB、`im/v1/images` ≤10MB；配置只能更严格，
  超平台上限可见报错、不 clamp；
- **媒体分支**：file/image/opus/video 分别校验；非 opus 音频源用
  `max_file_bytes`，转码输出用 `max_opus_bytes`；超限零外发；
- **文档/示例**：MANUAL/示例配置同步；删除旧 `max_media_bytes` 说明。

### 缓存纪元

| 项 | 0.44.6 | **0.44.7 实测** |
|---|---|---|
| 工具数 | 38 | **38** |
| `system_norm_sha256` | `c4e932604d074776…` | **`c4e932604d074776e340bb8643a0f6424c6048a2400dd67af24bbd3c6325965a`** |
| `tools_sha256` | `99fc9b2662ad8221…` | **`99fc9b2662ad8221e480822dd43ae9c13491e0fc6f4fe1db6e9d586a6f1a95f4`** |

### 验证

- L1：192/192，63.7s；
- L2：192/192（`DACH_SLOW_CACHE=1`），98.6s；
- 10k：project median 12.322ms / p95 26.196ms（passed）；
- L3 未运行（本版本不适用）。

## 0.44.6（2026-11-02 发布——飞书通知工具能力升级）

> 状态：正式发布（Forgejo 版本包；PyPI 不发布）。L1/L2 门禁通过；L3 不适用。

### 主线

- **`feishu_notify` 自包含出站工具**：`feishu_send` / `feishu_send_media` /
  `feishu_targets`；配置唯一来源 `[tools.feishu_notify]`；
- **`feishu_send`**：text / markdown / post / card；命名 target；显式
  chat_id/open_id；reply / thread / mentions；移除旧 `text`/`work_dir` 参数；
- **`feishu_send_media`**：本地图片/文件/音频/视频；`video_path` →
  `upload file_type=mp4` → `msg_type=media` 原生视频消息；非 opus 音频自动
  转 Ogg/Opus；路径限制在 work_dir、超大小/URL/目录可见报错；
- **命名目标**：`[tools.feishu_notify.targets.*]`，`enabled=false` 不暴露/
  不可发送，`default_target` 必须 enabled，target 与显式 ID 互斥；
- **CLI**：`/feishu targets list|discover|test`；`discover` 只调 `list_chats`，
  不启动长连接；
- **音频默认转 Opus**：非 `.opus` 音频经 `av==17.1.0`/libopus 转 Ogg/Opus（48kHz）后以原生 audio 消息发送；转换失败可见、不静默回退 file；
- **原生视频消息**：`video_path` 以 `file_type=mp4` 上传后使用 `msg_type=media` 发送（不再用 file 消息触发 230055）；
- **群配对 mention 修复**：`parse_pairing_payload` 从 `message.mentions.key` 精确删除 `@_user_N`（保留 `<at>` 兼容清理）；群 @ `pair <code>` 可正常计数/成功；
- **配对锁收尾**：stale lock（死 pid / started 超时 / 损坏超 grace）自动清理；活跃锁可见拒绝；`close()`/`atexit` 释放 pending 锁；
- **目标配对（Task 3）**：`/feishu pair <name> <chat|user> [label]` / `status` / `cancel`；短 WS 仅收 `im.message.receive_v1`；成功写同层 `.env` + `[tools.feishu_notify.targets.<name>]`；已存在 target 需确认，kind 改变清理旧 env；单实例锁；不写 InputQueue/不建会话；
- **渠道边界**：飞书入站渠道已归档；活动飞书面只有通知工具，不 import archive；
- **P1 收尾**：`feishu_send` 描述与 schema 对齐；media 先全量校验路径/caption 再外发；`resource_args` 补 target 且数组路径逐项生成资源；文档/示例同步。

### 缓存纪元

| 项 | 0.44.5 | **0.44.6 实测** |
|---|---|---|
| 工具数 | 36 | **38** |
| `system_norm_sha256` | `c4e932604d074776…` | **`c4e932604d074776e340bb8643a0f6424c6048a2400dd67af24bbd3c6325965a`** |
| `tools_sha256` | `e79d1ab68f690a5c…` | **`99fc9b2662ad8221e480822dd43ae9c13491e0fc6f4fe1db6e9d586a6f1a95f4`** |

### 验证

- 定向：`test_feishu_notify_pack.py` / `test_feishu_client.py` /
  `test_config_info_pack.py` 全绿；
- L1：192/192，53.5s；L2：192/192（`DACH_SLOW_CACHE=1`），52.5s；
- 10k：project median 11.956ms / p95 22.223ms（passed）；L3 未运行（本版本不适用）。

## 0.44.5（2026-11-02 发布前准备——请求体清理补丁）

> 状态：**候选发布物（未发布）**。本任务只做发布前准备，未 push / 未 tag /
> 未 publish；发布动作需另行授权。代码基线 `a9357111`，候选版本 **0.44.5**。

### 主线

- **请求体历史清理**：只改模型请求投影，清理已送达历史 `media` /
  `tool_results`；EventLog 原文、当前用户回合、当前工具批次不删除；
- **清理事件**：`sys_context_cleanup` / `sys_context_restore`（`sys_` 前缀，
  规则/目标/字节/占位符持久化；reset/revert/restart 可重建 active plan）；
- **手动 `/cleanup`**：`status | preview | apply | restore` 固定位置子命令；
  preview 不写事件；op-id 第一版手动复制；
- **`older_than_turns`**：用户回合边界自动清理当前回合之前、超过 N 个完整
  回合的历史，保留最近 N 回合；
- **`on_413`**：供应商 413 后按 serialized bytes 判断进展，仅
  `after < before * 0.95` 重试一次；不新增 provider/model 请求体配置；
- **`enabled=false` 总开关**：请求投影不应用任何 active cleanup overlay；
  active plan 仍可 `status`/`restore`，重新启用后恢复生效；
- **投影/展示边界**：`ContextManager.turns` 与 EventLog 不被永久改写；
  DisplayProjector 保留原文并显示 cleanup/restore control 标记；
- **0.44.4 发布后收尾**：修复 enabled 总开关语义、resume/`/new`/子代理
  清理设置透传、旧 0.44.4 wheel 归档（`dist/archive/0.44.4-released/`）。

### 缓存纪元

| 项 | 0.44.4 | **0.44.5 实测** |
|---|---|---|
| 工具数 | 36 | **36** |
| `system_norm_sha256` | `c4e932604d074776…` | **`c4e932604d074776…`**（零变化） |
| `tools_sha256` | `e79d1ab68f690a5c…` | **`e79d1ab68f690a5cff93da1c6d63e20540abb3adf3adc3b1290c4fb6c8e8caf2`**（无工具 schema 变化） |

### 验证

- 定向：`test_context_cleanup.py` 14/14；`test_request_cleanup_413.py` 5/5；
- L1：194/194，55.8s（直接运行，根 `dist/` 无旧 wheel）；
- L2：194/194，54.8s（`DACH_SLOW_CACHE=1`）；
- 10k：median 11.731ms / p95 24.047ms，`passed=true`；
- L3：3000 轮 `prefix_breaks=0`，peak 200.9MB，slope 0.05405，
  max window 0.0558，projection 3000=29.961ms，exit 0；
- 构建：`deeparche-0.44.5` / `deeparche_platform-0.44.5` 两档 wheel；
  `check_cache_epoch` / `check_lint` / `check_dist_manifest` /
  `test_dist_manifest_guard` 通过。

### 旧会话 / 旧 wheel

- 0.44.5 不改变既有 EventLog turn 结构；旧会话可继续按事件重放。新增
  cleanup 事件为可选控制事件，不要求旧会话迁移。
- 0.44.4 两档 wheel 已归档在 `dist/archive/0.44.4-released/`，保留原文件
  与哈希，不删除、不重建、不覆盖；0.44.4 tag/release commit 不变。

## 0.44.4（2026-11-01 发布——事件化收口 + 压缩用户历史策略）

> 状态：发布门禁通过；release commit / tag / Forgejo / conda 安装结果见
> `.tmp/research/0.44.4-final-release.md`。本版发布版本为 **0.44.4**；
> `0.45.0` 仅是内部任务标签，不是发行版本。

### 主线

- **T1 typed compaction**：压缩摘要/标记使用 typed 字段，不引入 XML 展示契约；
- **T2 no_response_timeout_s / discriminator**：摘要、标题、审批与判别型调用
  统一无响应 inactivity 语义；无响应 fail-visible，不留后台 future；
- **T3 DisplayProjector**：展示由 EventLog 纯投影生成，display cache 只作派生；
- **T4 revert/undo/file snapshot event_id/seq**：回退目标、分支头与快照统一
  使用事件坐标；undo 按 branch head 恢复，不再使用消息计数第二坐标；
- **T5 内存/零兼容收尾**：`DisplayState` 不再保存全量 thawed 事件副本；
  `SessionLog.truncate()` 与 `revert_to_message_point/count()` 删除；
  L3 内存斜率恢复门禁；
- **压缩后用户历史策略（内部任务 0.45.0）**：
  `pinned_user_policy="recent"` / `pinned_user_recent=10` /
  `tail_turns=2` / `tail_tokens=0`；视图为
  `system + summary + PinnedUser + R + S`；`T>0` 且完整回合不足 `T` 时
  返回 `nothing_older`，不折叠唯一现有回合。

### 缓存纪元

| 项 | 0.44.3 | **0.44.4 实测** |
|---|---|---|
| 工具数 | 36 | **36** |
| `system_norm_sha256` | `c4e932604d074776…` | **`c4e932604d074776…`**（零变化） |
| `tools_sha256` | `e79d1ab68f690a5c…` | **`e79d1ab68f690a5cff93da1c6d63e20540abb3adf3adc3b1290c4fb6c8e8caf2`**（无工具 schema 变化） |

### 验证

- L1：192/192，56.9s（wall 60.89s）；
- L2：192/192，56.6s（wall 60.55s）；`DACH_SLOW_CACHE=1`；
- 10k：median 12.058ms / p95 25.535ms，`passed=true`；
- L3：3000 轮 `prefix_breaks=0`，peak 201.0MB，slope 0.05385，
  max window 0.0564，exit 0。

### 不兼容声明

0.44.4 的 revert/undo 与文件快照事件坐标与 0.44.3 及更早会话不兼容；
按开发期零兼容约束不迁移旧会话，不提供兼容层。旧 session 的
`sys_prune`/`Part.pruned` 仍不兼容。

## 0.44.3（2026-10-31 已发布——resume 上下文恢复 + sys_prune 删除）

> 状态：**已发布**：release commit `43d56623`，annotated tag `v0.44.3`
> （`04c3e721…`，dereference `43d56623`）；`origin/dev` / `origin/main`
> / `dev_self_maintain` = `43d56623`；Forgejo 两档 wheel、下载哈希与
> conda base/python311 0.44.3 安装均已验证。
> 本版合并 `/resume` 历史上下文恢复（`12ed8b33`）与 `sys_prune` 自动裁剪
> 完全删除（`a0647346`，DEC-000028）。旧 session 的 `sys_prune`/
> `Part.pruned` 不兼容；不迁移、不加兼容层。工具响应拒绝/reclaim 与
> `truncate_result` 独立链路保留。

### 修复

- `/resume` 历史上下文：`ContextManager.from_events` 接受冻结后的
  `step_usages` tuple，恢复 `last` 与 `context_window`；历史 cost 行重新出现
  `[上下文状态]`（`12ed8b33`，REVIEW-000084）。

### 删除

- 完全删除 `sys_prune` 自动裁剪实现（`a0647346`，DEC-000028 / REVIEW-000086）。
- `CompactionPolicy` 的 `prune_enabled/protect/minimum`、`prune()`、
  `_pruned_note/_looks_pruned`、`_prune_stats/last_prune_plan`；
- `KIND_PRUNE`/`apply_prune`/`_proj_prune`/barrier，loop 前置 prune，
  `/compact` pre-prune；
- `Part.pruned/original_chars` 与序列化；
- `prune_before_compact`/`prune_protect_tokens`/`prune_minimum_tokens`
  配置与示例；
- `sys_prune` transcript 增量 patch；
- prune 测试、stress/coverage 的 prune epoch 分支。

### 缓存纪元

| 项 | 0.44.2 | **0.44.3 实测** |
|---|---|---|
| 工具数 | 36 | **36** |
| `system_norm_sha256` | `c4e932604d074776…` | **`c4e932604d074776…`**（零变化） |
| `tools_sha256` | `e79d1ab68f690a5c…` | **`e79d1ab68f690a5cff93da1c6d63e20540abb3adf3adc3b1290c4fb6c8e8caf2`**（无工具 schema 变化） |

## 0.44.2（2026-10-30 已发布——安全/成本修补）

> 状态：**已发布**：release commit `a18cf8ec`，annotated tag `v0.44.2`
> （`bc242140…`，dereference `a18cf8ec`）；发布时 `origin/dev` / `origin/main`
> / `dev_self_maintain` = `a18cf8ec`；Forgejo 两档 wheel、下载哈希与 conda
> base/python311 0.44.2 安装均已验证。不改变 0.44.0/0.44.1 历史 tag/wheel。
> 本版为 0.44.1 后的补丁：memory 特殊防护删除、`enabled=false` 接线、
> UsageLedger/压缩观测、`/config` 实际定价、`/resume` 成本上下文持久化。

### 修复

- 删除旧 memory 特殊审批防护；memory 回归普通 `permissions.toml` 规则
  （`7b7d3331`，REVIEW-000074）。
- `[tool].enabled=false` 接线：loader 返回 None 安静 skip；用户/agent/内置
  pack 均不注册，tool disabled 不输出 notice/warning；消费点同步
  （`4a90ba88` + `001e71ee`，REVIEW-000076）。
- UsageLedger 请求口径：`latest_request_usage` 不再回退 turn total；
  旧 ledger 无 last 时取 step_usages[-1]，无则 None；compaction end 记录
  `max_tokens/api_input/input_source`（`b6abfd96`，REVIEW-000072）。
- `/config` pricing：改成 `resolve_pricing` 当前模型实际命中价，显示
  input/output/reasoning/cache 与来源；未定价显示 unpriced
  （`20a07b57`，REVIEW-000077）。
- `/resume` 成本上下文：`CostTracker` 持久化/恢复 `last_ctx_input` 与
  `last_call_usage`；无 `last_call` 不再用本轮 total 冒充上下文
  （`ffc09c9b` + `f53744ca`，REVIEW-000079）。

### 缓存纪元

| 项 | 0.44.1 | **0.44.2 实测** |
|---|---|---|
| 工具数 | 36 | **36** |
| `system_norm_sha256` | `c4e932604d074776…` | **`c4e932604d074776…`**（零变化） |
| `tools_sha256` | `e79d1ab68f690a5c…` | **`e79d1ab68f690a5cff93da1c6d63e20540abb3adf3adc3b1290c4fb6c8e8caf2`**（本补丁不改工具 schema） |

### 验证

- L1：192/192，50.2s（wall 53.19s）；
- L2：192/192，49.5s（wall 52.4s）；200 轮 `prefix_breaks=0`；
  10k median 12.029ms / p95 24.077ms；
- L2 guard 的 RSS 未测量（`rss_peak_mb=0.0`），不据此声称 RSS 稳定；
- 两档 wheel 哈希与 Forgejo 下载一致；conda base/python311 均为 0.44.2；
- 不包含压缩状态链 HOLD（OUT-000062）或 commandcode 端点 0.44.3。

## 0.44.1（2026-10-30 已发布——安全修补）

> 状态：**已发布**：release commit `d14e5737`，annotated tag `v0.44.1`
> （`24f9d9f0…`，dereference `d14e5737`）；`origin/dev` / `origin/main`
> = `d14e5737`。Forgejo platform/product 上传成功且索引/下载哈希一致；
> conda base/python311 均安装 0.44.1。
> 本版包含 `/agent` 菜单去重、`code_index` 路径/符号链接边界与
> permission 文档纠正；均为 0.44.0 后的本地安全修补。post-release 文档
> 提交不改变已发布 tag/wheel/release commit。

### 修复

- `/agent` 菜单重复 `code`：REPL 补全与命令菜单统一走 `agent_options()`，
  discovered presets 优先，仅缺 `code` 时补 fallback；`code-agent` 保留
  （`e9779c3a`，REVIEW-000063 passed）。
- `code_index.index_dir` 工作区边界：拒绝空/`.`/`..`/绝对路径/越界/
  工作区根；`reset` 前双重校验，非法路径不 `rmtree`
  （`4d4ecdc7`，REVIEW-000064 passed）。
- `code_index.work_dir` / symlink：工具 schema 移除模型 `work_dir`，
  process entry 固定 ToolHost cwd；扫描跳过文件/目录符号链接，
  `_snippet` 拒绝 symlink/越界（`6a643ea9`，REVIEW-000065 passed；
  Windows symlink 权限受限时测试使用平台桩）。
- `ToolDef.permission` 文档/注释：统一为旧权限元数据 /
  `[model_calls.reviewer]` 审查信号；明确不强制 full/off 弹窗、不覆盖
  用户 allow/deny 规则（`cd4a964b`，REVIEW-000066 passed）。

### 缓存纪元

| 项 | 0.44.0 | **0.44.1 实测** |
|---|---|---|
| 工具数 | 36 | **36** |
| `system_norm_sha256` | `c4e932604d074776…` | **`c4e932604d074776…`**（零变化） |
| `tools_sha256` | `3a95b6ed15f31607…` | **`e79d1ab68f690a5cff93da1c6d63e20540abb3adf3adc3b1290c4fb6c8e8caf2`**（code_index 移除模型 work_dir schema） |

### 验证

- L1：192/192，54.7s（wall 57.49s）；
- L2：192/192，52.7s（wall 55.62s）；200 轮 `prefix_breaks=0`；
  10k median 12.277ms / p95 24.424ms；
- L2 guard 的 RSS 未测量（`rss_peak_mb=0.0`），不据此声称 RSS 稳定；
- Forgejo 两档 wheel 索引/下载 SHA-256 与本地一致；
- conda base/python311 安装 0.44.1，导入路径为 site-packages；
- 未构建/发布之外的文档同步不改变 tag/wheel/release commit。

## 0.44.0（2026-10-30 已发布——本地 Web/代码地图工具升级）

> 状态：**已发布**：release commit `be8cf25f`，annotated tag `v0.44.0`；
> `origin/dev` / `origin/main` = `be8cf25f`；Forgejo 0.44.0 两档 wheel 可下载，
> conda base/python311 已安装 `deeparche 0.44.0` / `deeparche-platform 0.44.0`。
> 本阶段升级内置 `webfetch`、`web_search`、`repo_map`，并完成 `code_index`
> 的 process ToolHost + FAISS FlatIP sidecar。
> 发布后的 CHANGELOG/.tasks/配置同步不改变已发布 wheel/tag/release commit。

### webfetch

- HTTP：拆分为 `webfetch`（GET/HEAD，只读/medium）与 `webfetch_mutate`
  （POST/PUT/PATCH/DELETE，high/permission=confirm）；两者共享同一 `_fetch`
  实现。自定义 headers/body/API-key header；不托管 cookie/session/OAuth。
- SSRF/redirect：逐跳校验，默认最多 3 跳；非 GET/HEAD 不跟随重定向；
  拒绝 userinfo/私网/回环/元数据/IPv4-mapped IPv6；跨 origin 重定向
  去除 Authorization/自定义敏感头。
- 输出：`format=text|markdown|raw`；HTML 实体/块级空白/标题/链接/列表/
  代码块子集；返回状态码、最终 URL、content-type、charset、title。
- 传输：gzip 解压；br 无标准库支持时明确 `webfetch/decode`；429/5xx
  仅 GET 可选单次 `retry=True`，POST/PUT/PATCH/DELETE 永不重试。
- 限制/错误：timeout/max_bytes/max_chars/取消/落盘；稳定错误前缀
  `webfetch/ssrf|redirect|http|timeout|content-type|decode|cancelled`。
- 工具 schema：`webfetch` 仅 GET/HEAD；`webfetch_mutate` 仅 POST/PUT/PATCH/
  DELETE，默认高风险/需审批；新增 method/headers/body/format/max_redirects/
  retry 字段；工具数 35→36，`tools_sha256` 更新。

### web_search

- 新增本地 `web_search`（仅 query/max_results）；provider 由 `[tools]` 配置：
  `websearch_provider = "searxng"` + `websearch_searxng_url`；
- 无 provider **不注册**；provider 不可达/坏 JSON/HTTP/超时/取消返回
  `web_search/*` 稳定错误；不回退、不伪造、不自动 fetch 搜索结果；
- 结果归一化 title/url/snippet/source，去重、数量/字符预算、落盘；
- 默认无 provider 时工具面 36；配置 SearXNG 后 37（`tools_sha256` 随会话
  tools 面变化，默认缓存纪元不变）。

### repo_map

- Python 保留 ast；JavaScript/TypeScript、Go、Rust、Java、C/C++、C#、Ruby、
  PHP 通过 `tree-sitter` + `tree-sitter-language-pack` 解析；
- 符号定义/调用引用进入同一 `Symbol/FileSymbols/PageRank` 管线；
  不支持扩展名、缺 grammar、语法错误 → 空符号 + 可见降级，不伪造；
- 单文件 2MiB 上限；进程内 `(path, mtime, size)` LRU（不写磁盘第二内容源）；
- 依赖：`tree-sitter==0.25.2`（MIT）、`tree-sitter-language-pack==0.13.0`
  （MIT OR Apache-2.0；win_amd64 wheel 16.9MB / 178 files / 解压约
  178.6MB；默认 platform 依赖，保证九语言默认可用）。

### code_index

- 工具改为 `run_mode=process`；`process_entry` 与 `/code_index` 命令共用
  同一 process entry（命令经 `ctx.tools.process_host`，不再 inline）。
- `manifest.json` 是唯一活动指针；`generations/gen-<uuid>/` 保存
  `vectors.f32 + faiss.index`。新 generation 完整写并 fsync 后，最后原子
  替换 manifest；旧 generation 在提交前保持可查询，提交后清理。
- manifest v3 记录 `generation/format_version/chunks/dim/vector_sha256/
  vector_bytes` 与 `index.{format,sha256,bytes,count,dim,model,base_url,
  normalized}`；旧 v1/v2 不再读取，index/query/status 均 fail-visible，
  要求 reset 后重新 index。
- 缺失/损坏/维度/模型/校验不符回退“当前 generation 的 vectors”做精确查询；
  不读取其他 generation；损坏 manifest/活动 generation 缺失可见报错。
- index/reset 使用跨进程单写者锁；manifest 用 `replace_with_retry` 最后
  原子替换；generation 临时目录/旧 generation 清理；reset 删除整个索引目录。
- 3.3k/10k sidecar 实测 p95 约 1.13ms/3.00ms（原 Python 约 319ms/964ms）；
  index 约 20.3MB/61.4MB；HNSW 不作为默认。
- 依赖新增 `faiss-cpu==1.15.1`（产品包 third_party；精确 Flat）。

### 批次 B：缺失 key

- `[tools.repo_map] max_file_bytes`：单文件解析上限（默认 2MiB）；
  `scan_project` / `parse_file` 使用，超限跳过并计入可见解析错误。
- `[tools.webfetch] max_redirects` / `max_body_bytes`：redirect 默认 3（硬上限 10）；
  请求 body 默认 2MiB（硬上限 2MiB），schema/函数/配置夹逼。
  `max_body_bytes=0` 表示不额外限制，仍受 2MiB 请求体硬上限约束；
  负数显式拒绝；仅作用于 `webfetch_mutate` 请求体，不改变响应 `max_bytes`。
- `[tools.websearch] max_results`：schema default 与函数缺省均取
  `ToolLimits.websearch_max_results`；配置 8 时默认/实际一致。
- `[tools.code_index] lock_timeout_s`：默认 30.0s，index/reset 的
  `_IndexLock` 使用；进程环境只传 `file` + `code_index` + 运行键子集，
  不再复制完整 `[tools]`。

### 工具命名空间与注册计划（0.44.0 D）

- manifest 新增 `[tool].prefix`（默认 `false`）：`prefix=false` 时 `tools`
  是最终 flat public name；`prefix=true` 时才生成 `namespace__local`。
  `tools/commands/config_requires` 声明与实际注册必须一致，整包原子拒绝。
- 产品 pack 与用户工具共用注册计划；内置 pack 全部 `prefix=false`，默认名：
  `goal_set/status/update/pause/resume/done`、`tools_audit`、`code_index`、
  `config_info`、`feishu_send`、`workspace_scaffold`、`plan_write/read/list`。
- 冲突/优先级（internal=0 / user=10）、scoped 配置视图、RuntimeNotice 与
  `/notices` 保持不变；internal/internal 由 `scripts/tool_conflicts.py` 守卫。
- 工具 schema 不含 namespace 自定义字段；`tools_sha256` 更新为
  `3a95b6ed15f3160703e3a8e9cb488d9428bdb32de097e12dde1ea68c0433e915`。

### 缓存纪元

| 项 | 0.43.1 声明 | **0.44.0 实测** |
|---|---|---|
| 工具数 | 35 | **36** |
| `system_norm_sha256` | `c4e932604d074776…` | **`c4e932604d074776…`**（零变化） |
| `tools_sha256` | `093426ffeb6393ab…` | **`3a95b6ed15f31607…`**（工具默认 flat；per-pack prefix 契约；0.44 D；webfetch body=0 描述） |

> 默认 `[tools.websearch]` 无 provider ⇒ 不注册 `web_search` ⇒ 默认工具面仍
> 为 36；显式配置 `searxng` + URL 的会话工具面为 37，其 `tools_sha256` 由该
> 会话装配计算（条件注册，不改变默认缓存纪元）。

### 最终门禁（2026-10-30）

- L1：**192/192**，43.0s（wall 45.81s）；`test_code_index_pack.py` 31.4s。
- L2：**192/192**，41.8s（wall 44.34s）；200 轮缓存守卫
  `prefix_breaks=0`；10k 投影 median **12.057ms**、p95 **22.573ms**。
- L3：3000 轮，`prefix_breaks=0`；RSS peak **189.1MB**，
  slope **0.0496MB/turn**（max window 0.0536）；投影
  100/1000/3000 = **0.685 / 8.221 / 26.973ms**。
- L2 guard 的 RSS 样本为未测量（`rss_peak_mb=0.0`），不据此声称 L2 RSS
  稳定；RSS 证据以 L3 真值为准。
- 发布：`v0.44.0` annotated tag 指向 `be8cf25f`；Forgejo platform/product
  上传成功，simple index 200，下载 SHA-256 与本地 wheel 一致；conda
  base/python311 均验证 `deeparche 0.44.0` 与 `deeparche-platform 0.44.0`。
- 门禁证据：`REPORT-000018` / `.tmp/research/0.44-final-l2-l3.md`；
  发布证据：`REPORT-000020` / `.tmp/research/0.44-release-publish.md`。

## 0.43.1（2026-10-28 发布——`dev_self_maintain`）

> 状态：**已发布（release commit/tag）**：annotated tag `v0.43.1` 指向
> `698a6495`（`origin/dev` / `origin/main` 已指向该 commit）；本机 `dist/` 有
> 0.43.1 两档 wheel。Forgejo 上传与安装验证未确认，远端 tag 查询因凭据失败
> 未验证。关闭独立审计确认的 P1/P2 与 webfetch redirect SSRF；不引入 0.44
> Web 能力、不改依赖、不改主 system/EventLog/审批 writer。

### 安全与正确性

- P1-1：`/new` / `/resume` 的 `copy_from` 改为 clone 独立 `CompactionPolicy`；
  新 loop 重绑自己的 prefix；产品 `ctx.components.compaction` 在
  `/new`/`/resume`（含 `--task` 续接）同步重绑，`/fork` 保持同一 policy。
- P1-2：Windows 内置 deny 对 `cmd` 命令名大小写不敏感；补 `diskpart` /
  `bcdedit` / `vssadmin`。
- P2-1：`cmd:` allow 的 remainder 按 shell 语义检查；Windows `\` 不作转义，
  补 `<`/`>`/`>>`/`2>` 重定向守卫。
- P2-2：摘要器新增 `supports_session_prefix` 能力标志；`LLMSummarizer`
  不再把“接受 session”误记为实际复用。
- P2-3：`event_context` 按调用传给 `LLMSummarizer`，clone 不继承旧 context。
- P2-4：新增 `latest_request_usage()`；resume 压缩种子取最后一次请求 input，
  `latest_usage()` 保留累计成本语义。
- P2-5：`instructions_files` 默认仅 `.md`、单文件 256KiB 上限、NUL/二进制
  拒绝；跳过可见 warn；保留 `~`/相对/绝对路径。
- P2-6：`CONTRACT.md` 登记 `SUMMARY_SYSTEM_PROMPT`。
- P2-8：修正 0.43.0 post-release 文档口径；`v0.43.0` tag 不重写。
- webfetch：重定向逐跳校验（最多 3 跳）、拒绝非 http(s)/userinfo/私网/
  回环/元数据/IPv4-mapped IPv6；内部 URL 校验失败返回可见错误。

### 验证（release）

- L1：**192/192**（本次仅版本/CHANGELOG 变化后重跑）。
- L2/L3：0.43.1 门禁已通过（REVIEW-000024）；本发布准备不重跑，
  仅版本/CHANGELOG 改动，无运行时差异。

> **0.43.0 post-release correction（0.43.1）**：`v0.43.0` tag 已发布；
> 下方 0.43.0 段的“release candidate（未 push / 未 tag / 未 publish）”
> 是发布前历史文案。不要 force-retag `v0.43.0`；以本注记和 0.43.1
> 发布记录为准。

### 缓存纪元

| 项 | 0.43.0 声明 | **0.43.1 实测** |
|---|---|---|
| 工具数 | 35 | **35** |
| `system_norm_sha256` | `c4e932604d074776…` | **`c4e932604d074776…`**（零变化） |
| `tools_sha256` | `093426ffeb6393ab…` | **`093426ffeb6393ab…`**（零变化） |

> 0.43.1 修复不改工具 schema/description；模型可见 tools 字节不变。

> **0.43.1 post-release 回写（2026-10-29）**：本地 annotated tag
> `v0.43.1` → `698a6495`；`origin/dev` / `origin/main` 已指向同一 commit。
> 本地构建产物为 `deeparche-0.43.1-py3-none-any.whl`（SHA-256
> `27d2e5a54bf52dd796df2d03e6ad254dda25d253c2b2d18dcafba285261c85ee`）与
> `deeparche_platform-0.43.1-py3-none-any.whl`（SHA-256
> `1e0537fa6f64b4c453d10af12ce902cf9e9611dd3fd6bff49adb8d9caa2f6c2a`）。
> Forgejo 上传、远端 tag 与安装验证均未确认；不得把本地 wheel 当作已发布
> 包。0.44 仍处于开发中，未 bump/tag/publish。

## 0.43.0（2026-10-27 release candidate——`dev_self_maintain`）

> 状态：**release candidate**（未 push / 未 tag / 未 publish）。本版补齐
> `todo` 工具的 `edit/delete` 与用户侧 `/todo`，完成 `instructions_files`
> 任意名称/`~` 支持，并将压缩摘要升级为标签化模板。工具 schema/description
> 变化，`tools_sha256` 更新；不新增事件、不注入 Context，模型主上下文缓存
> 前缀不变。0.42.0 的 RSS residual 未在本版宣称解决。

### 工具与命令

- `todo` 工具新增 `edit` / `delete`；用户侧新增 `/todo`
  （list/add/update/edit/delete/done）；模型与用户共用同一状态、锁和会话绑定。
- `instructions_files` 支持任意 `.md` 名称、`~` 展开、相对路径按 work_dir、
  绝对路径原样。
- 不新增第二套命令/工具路径；模型通道与用户通道继续分离。

### 压缩摘要

- core：`SUMMARY_SYSTEM_PROMPT` 升级为标签化摘要模板，使用 `[GOAL]` /
  `[TODO]` 等标签；标签只从待压缩对话提取，不读取/注入 goal/todo 工具状态；
  空标签省略，事实/推测/建议/未验证、已执行/执行失败/未执行分离，保留
  路径/ID/数字/错误码/命令原文，不虚构未执行动作。
- product：`SUMMARIZE_PROMPT` / `SUMMARIZE_PROMPT_INJECTED` **有意复用** core
  标签契约，仅追加 JSON `{"summary": "…"}`、`{guidance}` 与隔离式 `{turns}`；
  完整注入式 prompt **744 tok**，隔离式折叠渲染 **3409 tok**（**4.58×**），
  满足 `≤800 tok` 产品预算；不维护第二份标签列表。

### 验证（release commit）

- L1：**192/192**，**58.9s**（wall 63.6s）。
- L2：**192/192**，**54.1s**（wall 58.2s）；200 轮 `prefix_breaks=0`；
  10k 投影 median **12.131ms** / p95 **22.951ms**。
- L3：3000 轮 **482.5s**；`prefix_breaks=0`；RSS peak **188.9MB**；
  slope **0.04945MB/turn**（max window 0.053）；
  projection 100/1000/3000 = **0.694 / 7.794 / 27.129ms**；
  memory guard 240MB / 0.06MB·turn⁻¹ 通过。
- 详细命令、wall、JSON 报告路径见本次 pre-release 报告。

### 缓存纪元

| 项 | 0.42.0 声明 | **0.43.0 实测** |
|---|---|---|
| 工具数 | 35 | **35** |
| `system_norm_sha256` | `c4e932604d074776…` | **`c4e932604d074776…`**（零变化） |
| `tools_sha256` | `4f690fddf840c723…` | **`093426ffeb6393ab…`** |

> 仅 `todo` 工具 schema/description 变化；系统提示词与模型请求字节不变。

## 0.42.0（2026-10-27 known-risk 发布——`dev_self_maintain`）

> 状态：**known-risk 发布**。本版收口 Phase 0 / M1 控制面所有权与 P6
> 执行介质/监督网；不新增第二执行路径，不改模型可见前缀。
> **已知内存风险**：相对 v0.41.1 同机基线 RSS peak 约 +53%；3000 轮
> `RSS_total` 约 **188MB**、`RSS_product_like` 约 **180.2MB**；约 42MB
> residual 未精确归因；memory guard 240MB / 0.06MB·turn⁻¹ 通过，但**不承诺**
> ≤150MB 或 ≤160MB。发布接受该 known-risk；不把它写成“内存已优化”。

### 控制面所有权与执行介质

- M1.1 `SessionScope` / `model_calls` / 子代理归属：scope-owned 资源与成本，
  父成本只读派生；旧 WAL/SessionJournal 路径已删除。
- M1.2 审批/审计事实：`sys_approval` 单一 writer、`/resume` `/new` `/fork`
  重绑、工具生命周期事件；本地 TTY 与 bus 审批共用所有权边界。
- M1.3a/b `CallGrant` / `CallLease` / watchdog：取消先 revoke；审批唤醒收口；
  线程不可硬杀时只标 leaked/unknown，不伪装 reaped。
- P6.1/P6.1b `ToolHost`：process run_mode、JSON IPC、进程树回收、`outcome`
  透传；会话切换重绑 process host。
- P6.2/P6.2c Supervisor：startup heartbeat（`starting → ready → turn`）、
  startup grace、restart `RestartSpec` env 同步、trust fail-fast；真实
  `--supervise --task` normal/crash/hang/budget E2E 通过。
- P6.2d：L1 耗时恢复并稳定；runner 总耗时告警默认对齐 **120s**。

### 发布前修复（P7.5a—P7.3b）

- P7.6：增量 `TranscriptCache.refresh` 复用 `_CONTROL_KINDS`，
  `sys_approval` 与全量构建一致；requested 隐藏、approved/denied 可见。
- P7.7/P7.7b：子代理审批继承父/子实时 effective mode，子级只能更严格；
  未知策略 fail-closed；审批审计字段实时读取。
- P7.3b：Windows Job descendant 记账排除 `conhost.exe` 控制台宿主，
  quick-command flake 收口；真实后代仍被检出。
- P7.5a：仅只读审计口径修正，不是产品功能。

### 验证

- L1：**192/192**，**45.7s**（release final；wall 48.4s）。
- L2：**192/192，5/5 首轮全绿**，44.1–45.9s；200 轮 `prefix_breaks=0`，
  RSS 158.6MB；10k 投影 median **11.79ms** / p95 **24.344ms**。
- L3：3000 轮 **480.6s**，`prefix_breaks=0`；RSS peak **189.9MB**；
  projection 100/1000/3000 = **0.699 / 7.506 / 28.004ms**；
  memory guard 240MB / 0.06MB·turn⁻¹ 通过（slope 0.0504，
  max window 0.0528）。
- 同机 v0.41.1 两次 3000 轮（tag `v0.41.1` / `69a473ff`）：
  RSS **122.4 / 122.2MB**，elapsed 501.5/501.9s；workload 同量。
  0.42.0 相对 v0.41.1 **+53%**：1000 轮 events 9062 vs 5062（多 4000
  控制/生命周期事件）+ 0.42.0 新增 transcript cache（`_records` 4061）；
  v0.41.1 无 `orch/transcript.py`。
- 真实 Supervisor E2E：normal/crash/hang/circuit/untrusted 通过，不重复 turn。
- P7.3a flake：PID 复用假阳性、Job 退出记账滞后、复用 PID taskkill 已修；
  **L2 5/5 首轮全绿**（新系统复验）。
- P7.3b RSS：结构性增长已同机证实；guard 通过，但 +53% 仍需用户明确
  豁免，执行者不自行豁免。

### 缓存纪元

| 项 | 0.41.1 声明 | **0.42.0 实测** |
|---|---|---|
| 工具数 | 35 | **35** |
| `system_norm_sha256` | `c4e932604d074776…` | **`c4e932604d074776…`**（零变化） |
| `tools_sha256` | `4f690fddf840c723…` | **`4f690fddf840c723…`**（零变化） |

> 本版不涉及工具面 / 系统提示词 / 协议请求字节；缓存前缀零漂移。

## 0.41.1（2026-10-22 发布——`dev_self_maintain`）

> 状态：**已发布**（`__version__` = `0.41.1`）。补丁版：修复 CLI 启动阶段
> Ctrl+C 的默认 Traceback；固化分层测试与发版策略；并行闸门下的
> `test_process_tools` pidfile 竞态做有界等待。**无运行时行为回退**。

### 修复

- CLI 启动（配置 / MCP / 装配 / 接线）期间 `KeyboardInterrupt`：
  清理已创建 MCP/子代理资源，输出单行 `已取消启动。`，`exit 130`；
  进入 REPL / `--exec` 后标记关闭，运行期 `⌛ 取消中` / `[已取消]`
  逻辑保持不变（`core/loop.py` / `consume.py` 零改动）。
- `test_process_tools`：父/子进程 pidfile 在并行闸门下有界等待（≤5s），
  消除测试调度抖动导致的假失败；生产逻辑未改。

### 文档

- 新增 `.tasks/EXPERIENCE/分层测试与发版策略-20261022.md` 与
  `docs/通用经验/03_分层测试与发版策略.md`：L1 日常 / L2 发版 / L3 大重构
  三档测试策略与失败纪律；`CONTRADICTIONS.md` 记录“测试成本 vs 架构安全”矛盾。

### 缓存纪元

| 项 | 0.41.0 声明 | **0.41.1 实测** |
|---|---|---|
| 工具数 | 35 | **35** |
| `system_norm_sha256` | `c4e932604d074776…` | **`c4e932604d074776…`**（零变化） |
| `tools_sha256` | `4f690fddf840c723…` | **`4f690fddf840c723…`**（零变化） |

> 本补丁不涉及工具面 / 系统提示词 / 协议请求字节。

### 验证（L2）

- 全量闸门：**187/187**，87.2s（Windows conda 3.12.9；
  `DACH_ALLOW_NEWER_PY=1`）。
- 200 轮缓存守卫：**187/187**，82.6s；`prefix_breaks=0`。
- 10k 冷启动投影：median **11.682ms** / p95 **12.691ms**
  （hydrate 143.171ms 单列；硬阈值 50/80ms 通过）。
- `check_cache_epoch`：三行声明与实际一致；工作树干净后打本地 tag。

## 0.41.0（2026-10-22 发布——`dev_self_maintain`）

> 状态：**已发布**（`__version__` = `0.41.0`）。本版完成事件溯源单一时间线
> 与 God Class 架构债务清零，打通 Claude Thinking Signature 的协议中立旁路；
> 公共行为保持兼容，OpenAI 兼容请求字节零漂移。

### 重构

- 事件溯源收口：typed `PruneEvent` / `CompactionEvent` / `RevertEvent` /
  `ResetEvent`、`TimelineWriter` 单写者、单一时间线投影；`messages_log`
  降级为纯 UI 流，不再用于上下文重建。
- God Class 组合化：`SubAgentManager` 8 个 Service、`ProductRuntime` 5 个
  Service，零 Mixin 继承；子代理保持“完整主代理实例”的对等装配语义。
- 渠道统一：`ChannelPort` / `ChannelHost` + Feishu `InboundChannelPort`；
  `OutputHistory` 迁入 `product.cli.history`，core 剥离展示层语义。
- Claude thinking signature：`Part.thinking_signature` + `RequestView.reasoning`
  旁路；signature 只在 Claude Adapter 边界出现；无签名时省略 thinking
  （官方 R3 兼容），通用 messages 零供应商私有键。
- 工具/示例：Tool 注册示例规范化到 `examples/dev/{platform,product}`，
  新增真实 loader 的元数据一致性与 fail-fast 守卫。

### 性能与测试

- `ContextManager.turns` 增量投影缓存：消除长上下文全量重投影的 O(N²)；
- 缓存守卫三档：日常 50 轮、`DACH_SLOW_CACHE=1` 200 轮、3000 轮手动 soak；
- 全量闸门 187/187；黄金轨迹 G1–G4；`contracts_snapshot.json` 已同步
  （`LLMPort.stream` 增加可选 `reasoning=()`，仅加法变更）。

### 缓存纪元

| 项 | 0.40.0 声明 | **0.41.0 实测** |
|---|---|---|
| 工具数 | 35 | **35** |
| `system_norm_sha256` | `c4e932604d074776…` | **`c4e932604d074776…`**（零变化） |
| `tools_sha256` | `4f690fddf840c723…` | **`4f690fddf840c723…`**（零变化） |

> 本版无工具面/系统提示词变化；签名旁路只影响 Claude 请求，不改变缓存前缀。

### 验证

- 全量闸门：**187/187 通过**（90.0s，Windows conda 3.12.9 +
  `DACH_ALLOW_NEWER_PY=1`；含 `check_cache_epoch` / lint / dist manifest）。
- 10k 事件冷启动投影 Gate：**median 11.932ms / p95 12.804ms**
  （hydrate 149.092ms 单列；硬阈值 median < 50ms、p95 < 80ms 通过）。
- 缓存守卫：默认 50 轮通过；`DACH_SLOW_CACHE=1` 200 轮通过；
  3000 轮 soak：requests=6000、**前缀断裂 0**、耗时 521.3s、
  RSS 峰值 123.7MB、投影 100/1000/3000 = 0.747 / 8.897 / 28.063ms。
- 黄金轨迹 G1–G4 通过；G1–G3 哈希零漂移；真实 Claude Haiku
  (`claude-haiku-5-5`) 经 DeepArche 侧签名历史复测 200。

- 构建：`deeparche-0.41.0` 695,677 B（144 文件）· `deeparche-platform-0.41.0`
  1,024,466 B（132 文件）；`check_dist_manifest` 声明与产物双绿。
- 安装冒烟：platform-only 与 platform+product 两档 wheel 均可导入；
  `deeparche 0.41.0` / `python -m deeparche.product.cli.main --version` 输出正确
  （本机 pip 在 `--system-site-packages` venv 下卡住，改用 wheel 解包冒烟；内容与
  wheel 安装一致，已在封板报告注明）。

## 0.40.0（2026-10-21 发布——`dev_self_maintain`）

> 状态：**已发布**（`__version__` = `0.40.0`）。新增常驻进程能力，完成 shell
> 前台与常驻进程的职责分离。Phase 1（前台生命周期）已在 `15b1fb7` 完成；
> 本版补 Phase 2；同时完成供应商亲和 / 请求扩展、Prompt Cache TTL 与
> 可选保活、Cost 单源与展示口径收口。

### 新增

- `process_start / process_status / process_output / process_stop`：
  常驻服务/监听端口/watcher 的显式生命周期；Job Object / POSIX 进程组
  所有权；日志尾部读取；会话/工作区退出 `stop_all`。
- `core.process.ProcessRegistry` / `BackgroundProcess`：按工作区单源进程表；
  日志超过 10MB 自动终止；父进程退出后仍可 `stop` 清理后代。
- `{affinity_key}` 请求级亲和占位符 + `[providers.<id>.request_extensions]`
  顶层 body 扩展（如 `prompt_cache_key`）；供应商字段全部由用户 TOML 决定，
  内核不维护供应商列表。
- `[providers.<id>.prompt_cache]` TTL 接线（OpenAI `prompt_cache_options.ttl`
  / Anthropic `cache_control.ttl` 5m|1h）。
- `[cache] keepalive = off|smart|always` + `CacheKeeper`：原样快照重放、
  单飞 idle-only Ping、成本止损/窗口/低命中停止（默认 off）。

### 变更

- `shell_execute` 保持**有限命令**语义，不新增 `background` 参数；
  前台结束若发现后代，清理并提示改用 `process_start`。
- 工具数 31 → **35**（一次性的缓存纪元变更）。
- Cost 摘要改为分层 block（实时与历史回放一致），回合头合并为
  `✓ timestamp · elapsed | protocol`；不再输出 `[elapsed | stream]`。

### 修复

- **本轮缓存命中率**改为 `read / (miss + read)`（不再把最后一次请求的
  29% 当作本轮）；`[上下文状态]` 只保留窗口占用。
- **全局命中率**恢复，分母强制 `累计 API 总输入 input_tokens`
  （812.8K / 1.0M = 81.2%，不是 `read/(read+miss)`）。
- 新增本轮费用（`last_turn_cost`）、单次均费、平均每轮费用、
  平均生成耗时/请求；`/cost` 增推理/缓存写入明细。
- 统一 `CacheStats` / `TurnStats` / `GlobalStats` 单源；渲染层不做除法。
- **summarize** 系统调用在实际注入主前缀时使用主会话 affinity header；
  title/reviewer 使用 `session:task` 隔离 key（不污染主缓存）。
- 压缩前缀提供者改用 `mark_sent=False` 只读快照，不推进主上下文发送水位。
- 无缓存字段时本轮按 input 全算未缓存（不再显示“未缓存 0”）。

### 缓存纪元

| 项 | 0.39.1 声明 | **0.40.0 实测** |
|---|---|---|
| 工具数 | 31 | **35** |
| `system_norm_sha256` | `c4e932604d074776…` | **`c4e932604d074776…`**（零变化） |
| `tools_sha256` | `463c6b981af1540c…` | **`4f690fddf840c723…`** |

> 系统提示词未变；仅工具面新增 4 个进程工具。

### 验证

- 全量闸门：**184/184 通过**（165 套件 + 19 检查；发行复核 94.6s，并发 4；
  Windows conda base 3.12.9 + `DACH_ALLOW_NEWER_PY=1`；`check_cache_epoch`
  以 3.12.9 锚定通过；`check_python_syntax` 另在 python311 3.11.14 通过）。
- 构建：`deeparche-0.40.0` 689,432 B（142 文件）·
  `deeparche_platform-0.40.0` 1,005,252 B（125 文件）；`check_dist_manifest`
  声明与产物双绿。
- 安装冒烟：conda base 3.12.9 + conda python311 3.11.14 → `deeparche 0.40.0`；
  `--version` exit=0。
- Windows：`test_process_supervisor.py` 8/8；`test_process_tools.py` 8/8；
  `test_pricing.py` 20/20。
- Affinity/TTL：`test_template.py` 11/11；`test_model_calls.py` 10/10
  （含 CacheKeeper 原样快照/预算/低命中）；`test_llm_sampling.py` 6/6；
  `test_summarize.py` 12/12；`test_adapter_protocol.py` 5/5（TTL 透传）；
  `test_agent_loop.py` observer 生命周期通过。
- WSL Debian Linux：`test_process_supervisor.py` 8/8（GBK 用例按平台跳过）；
  `test_process_tools.py` 8/8。
- 缓存纪元：`check_cache_epoch.py` 通过；工具数 35，system 零变化。

## 0.39.1（2026-10-21 发布——`dev_self_maintain`）

> 状态：**已发布**（`__version__` = `0.39.1`）。补丁版：修正
> `x-opencode-session` 示例的会话亲和回归（`{uuid}` → `{session_id}`），并把
> 2026-10-21 的 TTFT 实测补充进定位报告。**无运行时行为变更**；`0.39.0` 段一字不动。

### 修复

- **示例配置** `examples/config/deeparche.example.toml`：
  `x-opencode-session` 由 `${MY_SESSION_TOKEN}-{uuid}` 改为
  `${MY_SESSION_TOKEN}-{session_id}`。`{uuid}` 是 **per_call**（每请求随机）⇒
  会让每个请求变成"新会话"，破坏 OpenCode Go 的粘性路由 + prompt-cache 亲和；
  厂商要求"一会话一个稳定 ID（含重试/resume）"。占位符表新增警示：
  会话亲和 header 用 `{session_id}`/`{uuid_session}`；`{uuid}` 仅用于
  `x-request-id` 类请求追踪。
- 项目内 2026-09-24 调研早已拍板 `{session_id}`；示例随 T8b 搬运回归为 `{uuid}`，
  本次修正。

### 文档

- `DOING/首token变慢-定位报告-20261019.md` 增补 **§七 2026-10-21 实测**：
  opencode-go / mimo / deepseek 三家的真实 TTFT、缓存、503 与 A/B 结论。
  结论：opencode-go 网关/上游非确定性（1–13s 抖动 + 503）；客户端请求前 2–5ms；
  直连 DeepSeek/MiMo 热轮 0.7–1.1s。
- `DONE/x-opencode-session会话亲和修正-20261021.md`：来源、实测边界、修正记录。

### 缓存纪元

| 项 | 0.39.0 声明 | **0.39.1 实测** |
|---|---|---|
| 工具数 | 31 | **31** |
| `system_norm_sha256` | `c4e932604d074776…` | **`c4e932604d074776…`**（零变化） |
| `tools_sha256` | `463c6b981af1540c…` | **`463c6b981af1540c…`**（零变化） |

> 本版只改示例配置与任务文档，**未触碰 system 组装/工具定义** ⇒ 缓存纪元零变化。

### 验证

- 全量闸门 `run_all_tests.py`：**182/182 全部通过**（163 套件 + 19 检查脚本）。
- `test_template.py`（文档同源 17 项）· `test_config_sync.py`（14 项）·
  `test_config_authority.py`（7 项）· `test_config_info.py`（12 项）·
  `check_doc_drift.py` 全绿。
- 两处真装：conda base 3.12.9 + conda python311 3.11.14 → `0.39.1`；CLI exit=0。

## 0.39.0（2026-10-20 发布——`dev_self_maintain`）

> 状态：**已发布**（`__version__` = `0.39.0`）。本版是 **CLI 展示层重构 + 成本口径根治 +
> 测试基准可复现**：启动台从"多源拼装"收口为单一渲染器（数据 → 纯渲染 → 唯一打印点），
> 新增 pyfiglet 静态 wordmark；成本行从单行改成三行口径分离并新增 API 请求计数；
> 修掉三处测试基础设施根因（解释器锚定、隔离目录清理、配置内容戳）。`0.38.3` 段一字不动。

### ⚠ 行为变更

1. **启动台版面**：交互启动改为分区（RUNTIME/SANDBOX/WORKSPACE/CONFIG/CAPABILITIES/
   CACHE）+ `quiet|normal|verbose` 密度；`--exec`/`--task` 启动输出为**一行**（quiet），
   不再打印完整横幅；非 TTY 无颜色/wordmark。依赖旧横幅文本的脚本需改。
2. **成本行三行**：`[本轮]` / `[上下文]` / `[累计]`；`本轮 new` → `未缓存输入`；
   `累计 in` → `API 输入（缓存重读/未缓存）`；新增 `请求 N 次`（`Usage.calls`）。
   **计价数学未改**；`format_full` 的"调用次数"拆为"用户轮次 · API 请求"。
3. **新依赖 `pyfiglet==1.0.4`**（MIT、纯 Python、零依赖；**懒加载**——仅交互 TTY 启动
   且非 quiet 时 import；缺失时静态回退）。依赖已同步 `pyproject.toml` /
   `requirements.txt` / `uv.lock` / `dist.toml`。

### 启动台统一渲染

- 新增 `product/cli/startup.py`：`StartupReport`（数据）→ `render()`（纯函数）→
  `print_startup()`（唯一打印点）；配置来源/信任/定价/沙箱提示/装配告警全部收口。
- 密度轴：`quiet`（`--exec`/`--task`）· `normal` · `verbose`（全量工具/命令）。
- 配色语义单源：结构 DIM · ok GREEN · warn YELLOW · err RED · 锚点 CYAN。
- `wcwidth` 显示宽度折行 + CJK 禁则；长中文/路径不溢出。
- `banner.py` 删除 28-print 启动横幅（保留信任展示与历史渲染）。

### wordmark

- `pyfiglet` `slant` 字体；**TTY 交互启动**才打印；窄终端整块丢弃；
  `ImportError` 静态回退；非 TTY/quiet 不 import、不打印。

### 成本展示 v2

- `Usage.calls`（单次=1，聚合求和，`to_dict/from_dict` 持久化）；
  `CostTracker.turn_calls` / `api_calls_total`；`core/loop` 每次 `done` 置 1。
- 无缓存字段按计价回退显示 `未缓存 = input`（不显示误导性 0/0）。
- `per_turn` 改存副本（快照纪律）；`print_cost_line` / `_render_history` 多行缩进。

### 测试基础设施（三处根因）

- `check_cache_epoch` 增 `ANCHOR_PYTHON=3.12.9`：解释器不一致报"环境口径"而非"代码变化"。
- 7 个测试的隔离目录 helper 收口到 `_test_bootstrap.scoped_user_config()`：有界重试 +
  只读 chmod + 失败可见告警（修 Windows `WinError 32` 假失败）。
- `approval_presenters._config_stamp` 改内容戳（path + mtime_ns + size + sha256）：
  修同 tick 写入假命中缓存。

### 缓存纪元

| 项 | 0.38.3 声明 | **0.39.0 实测** |
|---|---|---|
| 工具数 | 31 | **31** |
| `system_norm_sha256` | `c4e932604d074776…` | **`c4e932604d074776…`**（零变化） |
| `tools_sha256` | `463c6b981af1540c…` | **`463c6b981af1540c…`**（零变化） |

> 本版改动落在 CLI 展示层、成本展示、测试基础设施与依赖声明，**未触碰 system 组装
> 与工具定义** ⇒ 缓存纪元零变化（既有会话升级后前缀缓存不失效）。

### 验证

- 全量闸门 `run_all_tests.py`：**182/182 全部通过**（163 个测试套件 + 19 个检查脚本，
  48.2s；硬上限 120s）。
- `check_cache_epoch.py` 与本节声明一致；`check_feature_tree.py`（179 模块 + HTML）
  无漂移；`check_dist_manifest.py` / `check_dependencies.py` / `check_lint.py` /
  `check_python_syntax.py` / `check_doc_drift.py` 全绿。
- 真实 CLI：启动台逐区渲染正确（长中文/路径不溢出）；`--exec` quiet；wordmark 仅 TTY；
  成本三行口径与 `/cost` 同源。

## 0.38.3（2026-10-20 发布——`dev_self_maintain`）

> 状态：**已发布**（`__version__` = `0.38.3`）。本版是 **0.38.2 之后的装配链缺陷根治 +
> 真实 CLI 命令面审计**：完成 7 个装配族的审计与修复（模型派生状态收敛到单点、
> 恢复链参数语义、热重载覆盖、校验职责分离），并把 34 条命令逐一放在真实 CLI 上
> 跑通，修掉 10 处"静默失效 / 文案与事实相反 / 视图失真"。`0.38.2` 段一字不动。

### ⚠ 行为变更（仅一处，且是修 bug 的直接结果）

**未知子命令不再静默降级**：

- `/config <未知子命令>` 此前落到"显示当前配置"分支（退出码 0，用户以为查询生效）；
- `/persistent <未知子命令>` 此前落到"查看"分支（用户以为添加成功）。

现在两者都给出 `未知子命令：<x>——用法：…`。没有新增/删除命令、没有改任何配置
默认值、没有改审批超时语义。依赖"`/config bogus` 会打印配置摘要"的脚本会观察到
差异——那是被修掉的缺陷本身。

### 装配链审计（7 族 / 19 处缺陷，全部带守卫）

审计对象是"配置/模型/权限 → 装配产物 → 运行时引用"这条链上的漏接与双源。产出：

- **模型派生状态单点** `product/orch/model_state.py`（`resolve_model_state` /
  `apply_to_components`）：此前 provider/model/thinking/上下文窗口等派生值在多处
  各算一遍，切换后出现"显示已切换、实际仍用旧值"。四类写入点收敛为单源，并有
  `scripts/check_model_state_single_source.py` 静态守卫。
- **恢复链模型参数语义唯一**：`/resume` / `--task` 续接不再接受启动期模型的
  thinking / max_output_tokens 覆盖（旧上限会被带给被恢复模型；`thinking=True`
  还会把 `[models.<m>].thinking=false` 强行打开）。
- **通道 C 目标冻结**：reviewer 一类长驻对象的目标值不再随每次刷新重算。
- **继承源改 live 锚**：`components.model_ref` 成为系统调用的继承源，供应商/模型
  继承与用户显式档位在切换后仍然正确。
- **热重载覆盖补齐**：`/cd` 与 `/workspace use` 触发的重装配补齐了 hooks 源、
  倾向提示注入去重、`ctx.tools` 同步；`/cd` 的重装配后处理抽为单点。
- **校验移出产品代码**（用户裁定职责分离）：产品路径不再做"参数是否合理"的自检，
  校验一律归测试；落盘前只保留安全检查。
- 新增守卫：`test_model_state_matrix.py`、`test_assembly_registry_complete.py`
  （字段↔判据反射 + 变更点↔登记表 AST 双向）、`test_model_calls_follow_switch.py`、
  `test_inheritance_live.py`、`test_reload_chain_complete.py`、
  `test_service_face_wiring.py`、`scripts/check_tests_hermetic.py`（测试禁读写
  仓库 `.deeparche/`）。

### 真实 CLI 命令面测试：10 处修复

按"真实 CLI 跑→发现问题→修→再跑"循环覆盖 34 条命令及其子命令（`/config` 五子
命令、`/goal` 全生命周期与硬闸门、`/workspace` 写盘、`/sessions copy`、`/approval`
四模式、`/mcp`、`/skills`、`/code_index`、`/persistent`、`/thinking`、`/sandbox`…）。

- **`/cd` 相对路径以当前生效工作区为基准**：此前相对路径原样交给
  `resolve_work_dir`，其默认分支取**进程 cwd** ⇒ 在别的目录启动 CLI 时 `/cd .`
  会把工作区切到启动目录（实测从 harness 切到仓库根）。
- **`--exec` 单条失败不再丢整批**：一条写错（如展示层本地命令 `/display`）此前
  `return 2` 直接退出，后面的命令与 `--task` 全被丢弃；现在继续执行并在末尾以
  非零码收口。同时把"展示层本地命令不支持 `--exec`"与"真未知命令"分成两句，
  前者不再被报成"未知命令"。
- **`/font` 三处**：补全词表按轴拆分（第 0 位只列 `ui|session`，此前会补出
  `/font normal normal` 这种非法组合）；`/font ui`（缺档位）改报"缺少档位"而非
  "未知字号档位 ui"；成功提示不再声称"即刻生效 / WebUI 按 `/api/state` 渲染"
  ——那两处在役代码里不存在，改为如实声明生效面（WebUI 展示层已冻结归档，
  在役展示端 CLI/飞书不消费字体档位）。
- **`/config` 子命令判定收单到 `run_config`**：`session.cmd_config` 曾自带一份
  首词白名单，而 `run_config` 按剥离 `--file/--target/--examples` 后的首词判定
  ⇒ 选项前置时（`/config --file permissions get approval.enabled`）静默降级成
  配置摘要。同一病灶 2026-10-06 已复发过一次（`init` 漏白名单）。现在判定单点，
  `cmd_config` 不再持有词表。
- **非交互选择器列出候选值**：`/model` `/provider` `/resume` 无参时此前只打一句
  写死的"请用显式参数（如 `/resume <id>`）"——示例与命令无关且什么都不给。现在
  列出候选（超 20 条截断并指向查看命令），`select` 返回值语义不变。
- **`/goal update` 锁定语义文案纠正**：候选说明曾写"（锁定态拒绝）"，而
  `_guard_locked` 只拒 `actor != "user"`——用户命令在锁定态照改，模型工具被拒。
  同一会话内的对照实测确认了这一非对称语义，文案改为如实陈述。
- **`/agent-prompt-mode` 回执按三态各自的事实说**：此前是两分表达式（非 `system`
  一律说"user 前缀"），`auto` 因此在全新会话被说反。现在三档分别陈述。
- **`/persistent` 未知子命令可见拒绝**（见"行为变更"）。
- **`--task` 的消息并入会话共享视图**：`_run_task_stateful` 把本轮消息写在函数
  局部的 `messages_log`（落盘用它），未同步到 `main` 的共享列表（`/diff`、
  `/revert` 预览读它）⇒ 同一 `session_id` 下两张视图。实测后果：`--task` 写了文件，
  紧跟的 `/diff` 报"会话以来无文件变更"、`/revert` 预览说"无文件变更（只回退对话）"，
  而 approve 后却"文件已回滚"。修法：加 `shared_messages_log` 形参，收口处
  **切片赋值**（保列表身份——重新绑定会让 `command_ctx`/`env` 继续持有旧列表）。
  修复前后对照：`回退 4 条消息，无文件变更` → **`回退 6 条消息，恢复 1 个文件`**。

### 未采纳的一次改动（记录以免重犯）

`--exec` 下命令确认曾被改成"批处理立即拒绝"（依据"批处理没有决策方"，且当时
观测到 `/revert` 挂死且无待批提示）。该判断不成立，两条实证：① 批处理同样可以有
决策方——发布到总线后面板会打印待批 id 与 `/decide … allow|deny`，外部 approve
后 0.06s 即继续执行；②"看不到面板"是**缓冲假象**（管道捕获 + 超时杀进程时块缓冲
丢失）。该改动已撤回（`4b2e289`），恢复总线等待，并在面板新增一行"无人作答会一直
等；需要上限请设 `DACH_APPROVAL_TIMEOUT_S=<秒>`"。保留的净收益：命令确认注入抽成
`main._make_confirm` 单点（消除形参遮蔽、可单测）。

### 缓存纪元

| 项 | 0.38.2 声明 | **0.38.3 实测** |
|---|---|---|
| 工具数 | 31 | **31** |
| `system_norm_sha256` | `c4e932604d074776…` | **`c4e932604d074776…`**（零变化） |
| `tools_sha256` | `463c6b981af1540c…` | **`463c6b981af1540c…`**（零变化） |

> 本版全部改动落在命令层、CLI 展示层、编排层与测试，**未触碰 system 组装与工具
> 定义** ⇒ 缓存纪元零变化（既有会话升级后前缀缓存不失效）。

### 验证

- 全量闸门 `run_all_tests.py`：**181/181 全部通过**（162 个测试套件 + 19 个检查
  脚本，78.6s；硬上限 120s）。
- `check_cache_epoch.py` 与本节声明一致；`check_feature_tree.py`（代码树 + HTML）
  无漂移；`check_lint.py` / `check_python_syntax.py` / `check_doc_drift.py` 全绿。
- 真实 CLI 侧证据（本机 harness，`opencode-go` + `deepseek-v4.1-flash`）：
  `--task` 真实模型调用（含 `file_write` 落盘、缓存命中 99%）、MCP 全链路（模型
  自主 `mcp_restart` 自愈 → 导航 → 快照）、子代理、`goal__set`、`/resume` 恢复
  89 条消息会话、`/agent-new` 生成后被拒且零文件写入、**跨进程审批**（后台任务
  发布待批 → 前台 `/pending` → `/decide approve` → 任务继续落盘 → 审计）、
  `/approval reviewer`（reviewer 判定 `ask` → 回落人工 → 面板可见）、
  `/revert` 端到端（确认 → 总线 → approve → 文件回滚）、`/compact` 真实压缩
  （19 → 4 消息，摘要 ×1 / 逐字保留 ×2 / 折叠 ×15）、`/code_index`（增量复用 16 块）。
- **未验证边界（诚实声明）**：TTY 专属交互路径（确认弹窗按钮与快捷键、选择器
  网格、`/t` 转录、`/display`、`/clear`）本机无 TTY 环境，未做人工点验；这些路径
  由既有单元/集成测试与"TTY 路径不碰总线"类反向断言覆盖。

## 0.38.2（2026-10-19 发布——`dev_self_maintain`）

> 状态：**已发布**（`__version__` = `0.38.2`）。本版是 **0.38.1 之后的缺陷修复 +
> 测试基础设施加固**：补齐 reviewer 的模型继承、修 `plan_writer` 忽略注入的
> `work_dir`、让测试不再读写开发机仓库 `.deeparche/`（并新增机械守卫）、补齐
> 2026-10-19 默认值改动漏掉的断言。`0.38.1` 段**一字不动**。

### ⚠ 修复：reviewer 的模型继承只落地一半

2026-10-16 裁定「供应商继承与模型继承**必须成对**才叫继承会话」，但该原则只在
title/summarize 通道落地（`assembly` 传了 `fallback_model`），reviewer 路径只接了
`fallback_provider` ⇒ 未配 `model` 时落到该供应商的 `default_model`，与示例声明
（「两者成对」）和服务层注释均不一致。

修法（**实现补齐、声明不动**）：`ApprovalReviewer.from_config` 增 `fallback_model`；
`make_checker` / `default_safety_checker` 增 `model_getter`（live getter，与
`provider_getter` 同款）；`assembly` 的 `safety_checker` 注入处补 `model_getter`
（取 `cfg.start_model`）。

### ⚠ 修复：`plan_writer` 忽略注入的 `work_dir`

`register(registry, *, work_dir)` 收下 work_dir 却不用，`_plans_dir()` 内部读
`Path.cwd()` ⇒ 服务面/嵌入方用自定义 work_dir 时，计划文件仍落到**进程 cwd**，
与自身「路径硬约束」及 2026-10-11 裁定 A（work_dir 显式传入）矛盾。改为注册期捕获
`work_dir` 并显式传参；realpath 前缀校验、剥路径防逃逸等安全语义逐条保留。

### 修复：MCP 超时装配路径跟随单源 + 能力表补录 mimo-v2.6

- `orch/bootstrap.py`（stdio / url 两分支）与 `product/orch/agents.py`（预设级）的
  `timeout` / `tool_timeout` 改为**引用 `MCPServerConfig` 字段默认**（30→60 /
  300→1800），不留字面量副本；实测不写 ⇒ 60/1800，显式写 120/500 ⇒ 原样保留。
- 内置能力表补录 `mimo-v2.6-pro` / `mimo-v2.6-flash` / `mimo-v2.6-pro-ultraspeed`
  （`MODEL_LIMITS` / `MODEL_EFFORTS` / `MODEL_MODALITIES`）：`ctx=1048576`、
  `out=131072`、全模态、`efforts=low/medium/high`；未收录模型仍走 262144 兜底。

### 修复：示例配置 12 处过时/错误

`examples/config/deeparche.example.toml` 审计修正（MCP 超时、能力表说明、端点/别名等），
仓库本地级与用户级实例同步。

### 测试：不再读写仓库 `.deeparche/`，并新增机械守卫

仓库根 `.deeparche/` 是 **gitignore 的本机运行状态**，但有 11 处测试把它当配置/状态
落点：`make_checker(os.getcwd())` 会把开发机的 `[global] deny` 读进断言（本机含
`tool:shell_execute` ⇒ 审批分支不可达，实测 7 项误红）；
`create_sandbox(work_dir=os.getcwd())` 会把 docker 探测缓存**写进**仓库。

- 11 处改为 `scratch_path()` 隔离目录（+ `include_user=False`，必要处写入
  `permissions.toml`）；`test_sandbox` 三处实测不再改写仓库
  `.deeparche/sandbox_probe.json`（mtime 前后一致）。
- 新增守卫 `scripts/check_tests_hermetic.py`（AST 判据，不做文本正则）：`tests/**`
  里读配置的函数（`make_checker` / `build_rules` / `load_config` /
  `assemble_session` / `SystemModelCallService` …）用 cwd 当工作区即判红；允许
  `# hermetic-ok: <理由>` 申请例外。**检查脚本 17 → 18，全量闸门 170 → 171 项。**

### 测试：修挂死 + 补齐漏改断言 + 消除污染与假阳性

- `test_approval.py::test_confirm_reason_passthrough` 此前**挂死**（>90s 不返回）：
  它用 `os.getcwd()` + 默认 `include_user=True` ⇒ 读仓库实例 `[global] deny` ⇒
  `shell_execute` 被直接拒绝 ⇒ 不出 `confirm_request`；假 LLM 每轮重复同一调用、
  `max_turns=0` 不限制、且**被安全策略拒绝的调用不进 doom-loop 历史** ⇒ 无终止护栏。
  改为隔离工作区后 **9 passed / 1.4s**（此前在闸门里会占满 1800s 套件超时）。
- 补 2026-10-19 默认值改动**漏改的断言**：`[subagent] wait_timeout` /
  `wait_timeout_ms` → `0`（无限）；`allow_nested` / `allow_model_change` 的拒绝分支
  显式配 `false`（默认已改 `true`）。
- 判别型 5 项：`[providers.jev].api_key = "${DISC_TEST_KEY}"` 在配置加载出口统一解析
  后，未设即空串 ⇒ 判「缺少凭证」→ 一律 ask；在 `_workdir()` 补默认凭证前提
  （「无凭证 → ask」的负向用例仍用 `_key(None)`，语义不受影响）。
- `test_w02_agent_fields` 两项**仅串跑时红**：根因是 `test_model_override_dual_segment`
  的 monkeypatch 存档取自**错误的模块**（`sub_mod.build_llm_client` 不存在 ⇒ 存档
  `None` ⇒ `finally` 把 `providers.build_llm_client` 恢复成 `None`，后续调用者报
  `'NoneType' object is not callable`）——改为取自被改的那个模块。
- `test_features_extra` 的 `"p1" in d` 子串匹配会被随机临时目录名（如
  `skillrec_tfp1951s`）命中 ⇒ 单跑恒过、并发偶红；改按**路径组件**精确匹配。

### 文档

- `docs/feature_tree.html` 与 ARCHITECTURE 生成区重生成（同步 recall / shell 文档串）。
- 修正「修法 B 之后仍写旧行为」的陈旧注释：示例 TOML（reviewer 的 `model` 缺省、
  `[approval.reviewer]` 的 provider「必填」与 `timeout_s`「默认 30」）、
  `product/orch/reviewer.py` 与 `product/orch/model_calls/service.py` 的 docstring
  配置表、`docs/extending.md` 两处——统一为「缺省 = 当前会话供应商/模型（**成对**）」。

### 缓存纪元

| 项 | 0.38.0 声明 | **0.38.2 实测** |
|---|---|---|
| 工具数 | 31 | **31** |
| `system_norm_sha256` | `d3878ace540d93d9…` | **`c4e932604d074776…`** |
| `tools_sha256` | `1da535208aa99c49…` | **`463c6b981af1540c…`** |

> ⚠ `0.38.1` 段**未声明**缓存纪元（守卫按「未声明即无变化」约定跳过）——而本版实测
> 值与 0.38.0 声明不同，说明变化发生在 0.38.0→0.38.2 之间。**本版起每版必声明。**

### 验证

- 全量闸门 `run_all_tests.py`：**171/171 全部通过**（新增 `check_tests_hermetic.py` 0.9s）。
- `check_cache_epoch.py` 与本节声明一致；`check_feature_tree.py`（代码树 + HTML）无漂移；
  `check_lint.py` 零命中；`check_doc_drift.py` 4/4 一致（测试口径 153 + 18 = 171）。
- 15 个相关套件在**仓库根**（非隔离路径）串跑：167 passed / 0 failed。

## 0.38.1（2026-10-19 发布——`dev_self_maintain`）

> 状态：**已发布**（`__version__` = `0.38.1`）。本版是 **0.38.0 之后的缺陷修复**：
> 修「切换供应商/模型后模型参数未按新模型重解析」这一族**装配遗漏**
> （实测表现为供应商 400），并校准示例端点。`0.38.0` 段**一字不动**。

### ⚠ 修复：切换路径上的「模型参数陈旧值」族（同一根因，5 处）

**根因（一处，症状多处）**：`resolve_model_config(model, toml, cli)` 的 `cli` 契约是
**"None = 未显式指定"**；而切换路径把**当前会话已解析出来的**模型参数
（`thinking` / `thinking_effort` / `max_output_tokens` / `context_window`）
当成 `cli` 显式覆盖传了进去 ⇒ 这些**为上一个模型解析的值**压过新模型的
`[models.<新模型>]` 配置与内置能力表。

**实测症状**（用户报障）：
```
> /provider mimo                 # 从 opencode-go/deepseek-v4.1-flash 切到 mimo
  model: mimo/mimo-v2.6-flash | thinking: on (low)      ← 档位被沿用（应为 medium）
> 你好
  error: Stream error: Error code: 400 - {'message': 'Param Incorrect',
    'param': 'max_tokens is too large: 393216. This model supports at most
     131072 completion tokens'}
```
`393216` 正是上一个模型（deepseek）的输出上限——被原样带给了 mimo。

| # | 位置 | 症状 |
|---|---|---|
| 1 | `product/orch/actions/agent.py::_switch_provider_model`（`/provider` `/model`） | **主症状**：输出上限与思考档位沿用旧模型 |
| 2 | `product/orch/actions/agent.py::cmd_agent`（`/agent` 预设带 `model`） | 同族：用 `cur.max_output_tokens`（当前模型值）建新模型的 adapter |
| 3 | `product/orch/actions/agent.py::cmd_resume`（`/resume`） | 同族：把当前进程的模型参数传给**被恢复的**模型 |
| 4 | `product/orch/actions/helpers.py::_current_model_efforts` | 同族（只读 `thinking_efforts`，无实害，一并纠正） |
| 5 | `product/api/runtime.py`（服务面恢复） | 恒塞 `thinking=True` 当覆盖 ⇒ 会把 `[models.x] thinking=false` 强行打开 |

**修法（单源原则）**：模型参数一律**按目标模型重解析**；只保留**用户显式选过的**
思考档位——判据是 `session.checkpoint["thinking_effort"]` 存在（只有 `/thinking` 会写它，
`/resume` 也据此恢复）。切换后 `ctx.*` 同步为新模型的值。

**回归锁**：`tests/test_commands_side_effects.py` 新增/升级 3 条——
`/provider` 切到 `mimo-v2.5-pro` 必须收到 **131072**（不得是旧模型的 393216）·
用户显式档位在切换后仍保留 · `/agent` 预设换模型时参数按目标模型重解析。

### 校准：示例与三处实际配置的端点模型名（用户裁定）

- `[providers.deepseek]`（官方直连）：模型名用 **`deepseek-flash`**（4.1 代官方名），
  不再写 `deepseek-v4.1-flash`；`models` / `default_model` / `pricing` / 注释同步。
  ⚠ 副作用为正：`MODEL_LIMITS` 里就有 `deepseek-flash`（ctx 1M / out 393216），
  而 `deepseek-v4.1-flash` 未收录 ⇒ 改用官方名后能力表才真正命中。
- `[providers.commandcode-gota]`：`default_model` → **`deepseek/deepseek-v4.1-flash`**。
- 同步范围：`examples/config/deeparche.example.toml` + 本地级 `.deeparche/deeparche.toml`
  + 用户级 `~/.deeparche/deeparche.toml`（三处同源，沿用既有做法）。

### 验证

- 真实 CLI 端到端：`--exec "/provider mimo" --task "你好"` ⇒ **无 400**，
  且切换后正确显示 `thinking: on (medium)`（修复前为 `low`）。
- 全量闸门：仅剩 1 项仓库既有失败 `test_subagent.py::test_confirm_handler_approve`
  （已用 `git archive HEAD` 纯净副本对照证明与本版无关）。
- 三份配置 `tomllib` 解析通过；`test_commands_side_effects.py` 17/17。

## 0.38.0（2026-10-19 发布——`dev_self_maintain`）

> 状态：**已发布**（`__version__` = `0.38.0`）。本版是**默认值放宽**专项：
> 先把全量默认值盘点成表（814 项），再按「用户在未显式决策时不得被默认限制
> 削能力/拒请求/中断流程」逐批放宽。**行为变更较多**（流程中断阈值、超时、
> 截断预算、子代理闸门、goal 预算、压缩 pinned 语义反转），另新增 12 个配置键。
> 依据与逐项证据：`.tasks/DOING/全量默认值盘点-报告-20261019.md` 与
> `默认值放宽-批次1+2-执行记录-20261019.md`。`0.37.0` 段**一字不动**。

### ⚠ 行为变更：流程自动中断（`core/loop`、`core/compaction`、`product/orch/goal`）

| 项 | 前 → 后 | 说明 |
|---|---|---|
| `[agent] doom_loop_force_end_threshold` | 5 → **10** | 同参重复调用在合法场景（轮询等待/重试同一命令）会超 5 次，5 次门槛把合法重试误判为死循环 |
| `[agent] recycle_max_per_turn` | 2 → **5** | 端点抖动时 2 次回收即熔断，吃光"改小参数重试"的机会 |
| `[compaction] max_consecutive_compactions`（**新键**） | 硬编码 2 → **默认 0（不限）** | 旧值会**闩锁成永久停压**（压缩正是让实计回落的手段，停压后回不去；源码注释自述实测 ctx 涨到 194.3K/262.1K 仍未压缩） |
| `[compaction] economy_min_tokens` | 400 → **0** | 压不压由用户意愿决定；旧值让小步增量会话长期不压缩 |
| 未收录模型 `context_window` 兜底 | 0 → **262144（256k）** + 保留可见告警 | 旧值 0 ⇒ **压缩判定整体暂停**（等于压缩功能失效） |
| `[goal] max_rounds / max_cost / max_no_progress` | 10 / 5.0 / 3 → **0（不限）/ 200.0 / 20** | 并实现「**上限 0 = 不限**」语义（`gate_reason` 与 `set_goal` 的"只能收紧"校验均按 0 跳过——否则 `rounds_used >= 0` 恒真 ⇒ 目标一建立就暂停） |
| `[goal] auto_continue` | true → **false** | 改手动唤醒（自动续跑 + 宽预算会自行推进烧预算）。⚠ 文档已写明：`max_rounds=0` + `auto_continue=true` ⇒ 续跑不收敛，需自行给有界预算 |

### ⚠ 行为变更：子代理闸门（`orch/subagent*`）

| 项 | 前 → 后 | 说明 |
|---|---|---|
| `[subagent] max_concurrent` | 8 → **0（不限）** | 保守小配额会让使用者中途受挫（对齐 2026-09-13「默认开放」原则） |
| `[subagent] allow_nested` | false → **true** | 默认允许模型**申请**嵌套；模型不申请时实例参数仍默认 false ⇒ 默认不嵌套 |
| `[subagent] allow_model_change` | false → **true** | 默认允许申请换模型/调档；候选模型可用 `[subagent] model_allowlist` / `model_denylist` 收窄 |
| 子代理类型 `persistent` | false → **true** | 默认落盘可续接。**配套**：装配未提供 `session_mgr` 时，模型**显式**申请仍拒（申请模式不变）；**类型默认**触发则**降级为无状态 + 可见告警**（默认值不得拒绝请求） |
| `[agent] max_parallel_tools` | 4 → **8** | 4 线程在常见批量下被串行化，拖长单轮墙钟（单源常量，一处改全链生效） |

### ⚠ 行为变更：超时放宽（`llm`、`core/types`、`core/sandbox`）

| 项 | 前 → 后 |
|---|---|
| `llm.constants.DEFAULT_TIMEOUT_S`（连接层单源） | 120 → **300**（`[providers.*].timeout` 缺省、通道 C 含摘要缺省、子代理模型调用缺省**全继承**） |
| `[[mcp.servers]] timeout` / `tool_timeout` | 30 → **60** / 300 → **1800**（⚠ 两键 **0 = 立即超时**，不是"不限"） |
| `[subagent] wait_timeout_ms` / `wait_timeout` | 1 小时 → **0（无限）** |
| `[sandbox] timeout_s`（**新键**） | 硬编码 30 → **默认 600** |
| 开发期脚本子进程超时（`run_all_tests` / `check_lint`） | 900 → **1800** |

### ⚠ 行为变更：预算/截断放宽（`[tools]` 域 = `builtin/limits.py` 单源）

| 项 | 前 → 后 |
|---|---|
| `result_truncate_limit`（= `core.tools.DEFAULT_RESULT_TRUNCATE_CHARS`） | 20000 → **50000** |
| `read_default_lines` / `grep_max_results` / `glob_max_results` | 500 / 200 / 500 → **2000 / 1000 / 2000** |
| `grep_line_max_chars` / `grep_file_max_bytes` | 200 / 10MiB → **1000 / 50MiB** |
| `webfetch_timeout_s` / `webfetch_max_bytes` | 30 / 2MiB → **60 / 10MiB** |
| `recall_max_hits` / `recall_snippet_chars` | 10 / 300 → **50 / 1000** |
| `repo_map_token_budget` / `repo_map_max_files` | 2048 / 500 → **8192 / 2000** |
| `skill_file_list_max` / `persistent_max_tokens` | 10 / 2048 → **50 / 8192** |
| `subagent_session_limit` / `subagent_list_limit` | 50 / 30 → **200 / 100**（与 `orch/subagent_sessions` 兜底**双向同值断言**锁定） |
| `[compaction] prune_minimum_tokens` | 20000 → **10000** |
| `[goal] inject_text_max` | 400 → **2000** |
| 摘要输入截断（内核 + 产品两处） | 500/1000 → **4000/8000** |
| `auto_title.TITLE_MAX_CHARS` / `list_tree max_entries` | 24 / 400 → **48 / 2000** |

### ⚠ 行为变更（**语义反转**）：`[compaction] pinned_*`

- `pinned_user_tokens`：1500 → **0**，且 **0 的语义由「不 pin」改为「不限」**——
  对齐平台「0 = 不限制」惯例；想恢复"超过就交给摘要"的老行为请显式写上限。
- `pinned_window_frac`：0.15 → **0（不限）**，校验由 `0 < x ≤ 1` 放宽为 `0 ≤ x ≤ 1`。
- 消费方 `_pinnable_user_tokens` / `_partition_fold` 同步（`<= 0` 一律视为不限）。

### ✚ 新增配置键（12 个）

`[compaction] max_consecutive_compactions` · `[compaction] summary_timeout_s`（内核摘要总超时
90 → **300**，此前**产品路径完全不可达**）· `[model_calls.<name>].max_retries`（硬编码 0 →
默认 **3**；0 = 不重试）· `[sandbox] timeout_s` / `memory_limit`（默认 512m）/ `pids_limit`
（默认 256）· `[sandbox] env_whitelist_extend` / `env_whitelist_replace` /
`env_whitelist_mode`（三态，二选一）· `[tools] media_max_base64_mb`（默认 = 协议官方上限
50MB；⚠ 往上调无效果，实用方向是收紧）。

**其中 `[sandbox]` 五项与 `[compaction] summary_timeout_s` 此前是"死旋钮"**——core 里有，
但产品路径（`build_sandbox` / 装配链）根本不传 ⇒ 配了不生效。本版补齐 4 跳透传。

### ✚ 数据补全：媒体扩展名（`core/media`）

28 → **43** 项。修一处**纯数据缺陷**：`.m4v` / `.mp2t` 早就在 `VIDEO_MIMES` 里却
**没有扩展名入口**（等于编不出来）；另补 `.mpg/.mpeg/.ogv/.3gp/.jfif/.jpe/.dib/.apng/
.ico/.mp2/.m4b/.oga/.aif/.aiff/.weba`。`.ts` **继续排除**（与 TypeScript 冲突）。

### 文档与资产

- 根 `README.md` 测试口径 163/145 → **153 套件 + 17 检查 = 170 项**（漂移根因：
  `check_doc_drift.py` 只校验 `code/deeparche/README.md`，根 README 不在网内）。
- `shell_manual` 超时改为按 `ToolLimits` **单源渲染**（不再写死"30 秒"）；
  `webfetch` 工具 schema 的 "2MB" 改 f-string 跟随单源；`bootstrap` / `loop` 注释
  去掉写死的 `20000` 改只写常量名——**根治"改了数值注释就过期"这一类漂移**。
- `code/deeparche/README.md` 的 CLI 示例去掉已删除的 `--protocol`。
- 示例配置（`deeparche.example.toml` / `agent.example.toml`）全量数值同步 +
  新键注释；`docs/extending.md` / `CONTRACT.md` 同步。
- **兼容性默认 12 项清单化**：`.tasks/DOING/兼容性默认清单-20261019.md`
  （逐项 file:line / 兼容什么 / 移除代价 / 建议）；**未移除任何代码**。
  并纠正盘点报告 3 处错误（`result_truncate_limit` 与 `summary_prompt` 是现行正式
  键、应划出兼容清单；12 项被写成 10 项；未区分移除代价）。

### 验证

- 全量闸门：**仅剩 1 项仓库既有失败** `test_subagent.py::test_confirm_handler_approve`
  （已用 `git archive HEAD` 纯净副本对照证明与本版无关）。
- 静态守卫全绿：功能树（重生成后一致）/ 缓存纪元 / lint / 依赖层规则 / 文档漂移 /
  单源检查 / 多构建守卫。
- 真实链路：CLI 启动冒烟 exit=0；35 项生效值直读确认（不是"配了不生效"的静默死键）。

### 已知未做（`[未执行]`，已单独立项）

- **#54 支持子目录 `.gitignore`**：勘定发现原前提不成立（`code_index` 早在
  2026-10-14 就复用了同一个 `load_ignore_rules` ⇒ 不存在"两套 ignore 语义"），
  剩下的"读子目录 `.gitignore`"属**新增能力**，有性能与语义扩张风险 ⇒ 建议先做
  性能试点，单独立项。
- **#45 `output_store` 自动清理**：用户裁定**不做**（会删旧落盘文件，有风险）。
- `[providers.*].timeout = 300` 由 `DEFAULT_TIMEOUT_S` 统一承担（不再单列键）。

## 0.37.0（2026-10-19 发布——`dev_self_maintain`）

> 状态：**已发布**（`__version__` = `0.37.0`）。本版以**修复**为主（压缩四处 +
> 文件工具两处 + Windows 健壮性），另新增 1 项检查（169 → **170** 项）。
> 无配置项破坏性变更。`0.36.3` 段**一字不动**。

### ⚠ 行为变更：压缩（`core/compaction`）四处

| # | 问题（修前实测） | 修法 |
|---|---|---|
| 1 | **压缩永久失效**：tail 分区"跳过超预算的重轮、却继续累计轻轮" ⇒ `tail_start` 塌到 0 ⇒ `region` 空 ⇒ `nothing_older`。长单回合 agentic 跑（重工具轮 + 简短过程说明）**ctx 涨到 194.3K/262.1K（74.1%）、0 次压缩、无任何告警** | tail 预算行走改为**含不下即停**（`tail_start` 是连续后缀，边界只能"停"不能"跳"） |
| 2 | **多次压缩结构性不可能**：压缩标记存 `role="user"`（模型必须看到摘要），却被计入"回合边界" ⇒ 第 1 次压缩后 `_rounds_start(turns, 2)` 返回 0 ⇒ `region` 空。**任何 `tail_turns` 取值都无法多次压缩**（`=N` 恰在第 N 次后失效） | 标记**不占回合边界**（判定单源 `_is_compaction_turn`） |
| 3 | **轮次进行中压缩会中止运行**：持久化守卫拿 `len(messages_log)` 当上界，而自动压缩发生在轮次进行中（日志尚未填充）⇒ `tail_start=24 超出消息日志长度 1` 抛错 | ① 坐标基准唯一化（标记不参与分区——内核索引与存储 `body` 下标**同基准**）；② 上界改比**视图长度**（内核随事件给出） |
| 4 | 越硬阈值却压不动 **完全静默**（"压缩永久失效"无人察觉） | `stuck_reason` + `compaction_stuck_notice`（原因变化时**一次性可见**告警；事件流不进消息字节） |

**另**：逐轮折叠权重口径收敛为"**该轮自身内容量**"（此前"实计优先"读 `turn.usage`
——而它是**调用级累计**，实测某会话末轮权重 2043260 ≈ 会话累计 2.0M，而自身内容
仅 ~40 token ⇒ 与其余轮**量纲不一致**，排序失真）。

**实测**：真实 CLI 40 轮长跑 —— 压缩 **#1/#2/#3 全部触发**（`source=model`）、
任务未中断、结束 ctx **32.2K/262.1K（12.3%）**。

### ⚠ 修复：文件工具（`builtin/file_io`）两处

- **NUL 判定被编码探测绕过**：三步判定（BOM / NUL / 编码）顺序散落在调用方 ⇒
  含 NUL 的文件只要开头是合法 UTF-8 前缀就被当**文本**读入。现收成单一入口
  `sniff_text`，顺序成为**函数内部不变量**（BOM → NUL 全量 → 编码窗口）。
- **8KB+ CJK 文件被误拒**：编码探测按"整段可解码"判定 ⇒ 现按**合法前缀**判定。

### Windows 健壮性：`os.replace` 有界重试**单源**

`core/atomic.replace_with_retry`（占用类错误 `WinError 5/32` 才重试，非占用类
**立即抛**）。此前 7 处 `os.replace` 只有 `config_write` 一处带重试 ⇒ 同一
"瞬时占用"flake 在**审批总线**复现 3 次（`WinError 5`，单跑恒绿）。

### 底座净化 / 测试基建

- 可见性链清 **3 处旧数据兼容**（连续-assistant 合并分支 / `thinking` 旧键 ×3 /
  `stamp_ts` 同函数双名）——按"开发期不做兼容"。
- 暂存室清理**只读感知**：`rmtree(ignore_errors=True)` 静默吞掉只读文件的
  `WinError 5` ⇒ 332 室 / 330k 文件 / 497MB 长期残留，且每次闸门白烧约 3 分钟。
- 并发闸门"偶发失败"真因：`check_scratch_isolation` 的自证探针撞上并行套件的
  归属窗口 ⇒ 旁观者被顶罪（`EXCLUSIVE_SUITES` 独占运行）。
- **新增检查项 `check_spawn_no_window.py`**：闸门/发行链的每个 `subprocess`
  调用必须带 `creationflags`（父进程无控制台时会弹控制台窗口——W3-7 实测上百个
  闪烁窗口；当次修复只覆盖闸门自身 2 处，套件内部 10 处从未覆盖）。

### 已知边界（**如实标注**）

- `/resume` 后压缩视图对"**单回合中压缩**"形态仍**回弹**（实测 32.2K → 100.0K）：
  单回合中压缩时**存储顺序 ≠ 视图顺序**（`messages_log` 回合末才填充 ⇒ 标记落在
  消息流最前）。⇒ 多次压缩目前**只在同一进程内**成立。根因与方案见
  `.tasks/TODO/resume后压缩视图回弹-存储与视图顺序不一致-高危-20261018.md`。

## 0.36.3（2026-10-16 发布——`dev_self_maintain`）

> 状态：**已发布**（`__version__` = `0.36.3`）。本版一处**行为变更**
> （skills 扫描深度）+ 一处新增配置。`0.36.2` 段**一字不动**。

**⚠ 行为变更：skills 扫描深度默认改为「只扫第一层」**

| 项 | 说明 |
|---|---|
| 问题 | `builtin/skills.py::_scan_directory` 用 `os.walk` **无深度约束**（隐含设计）⇒ 合集包（一个技能内含数十个子技能）被**平铺**成数十个独立技能；而 `docs/extending.md:578` 的约定本就是 `<技能目录>/<skill-name>/SKILL.md`（**一层**）——**实现与文档不一致**（2026-09-15 那次"口径收紧"只收紧了文件类型，没管深度） |
| 变更 | 新增 `[skills] scan_depth`，**默认 `1`**（只扫第一层）——**合集包算一个技能** |
| 迁移 | 需要旧的平铺行为：显式写 **`scan_depth = 0`**（`0 = 不限`，与 `[tools]` 的 `0 = 不限` 同一惯例） |
| 实测 | 用户环境 用户技能目录：**209 → 85**（= 第一层目录数）；真实 CLI 启动横幅 `Skills: 发现 85 个` |

**新增配置**

| 键 | 默认 | 说明 |
|---|---|---|
| `[skills] scan_depth` | 1 | 扫描深度：`1` = 只扫第一层（`<技能目录>/<名>/SKILL.md`）；`N` = 最多 N 层；`0` = 不限（递归全树） |

**架构（底座出 API，产品读配置）**：底座（`builtin/skills.py`）**只认数值参数**
——不读配置、不认识 `[skills]` 节（平台零约定）；产品（`make_skill_manager`）
读配置传入，是**唯一构造点** ⇒ `main.py` / `runtime.py` / `assembly.py` 三处
入口自动一致。非法值**可见报错**（不静默回退）。

**缓存稳定性**：skill 清单**不进 system/tools 字节**（工具描述是稳定契约、
不含数据——`skills.py:401-402` + `tests/test_skills_resume.py:168` 断言）
⇒ `scan_depth` 变化对前缀缓存**零影响**。

**验证**：全量闸门 **166/166**；单测三档深度（默认 / N 层 / `0`=不限 / 隐藏恒
不扫）+ **默认值单独断言**（红证实测暴露：只测显式档位时改默认抓不到回归）；
真实环境 85/209；真实 CLI 横幅 85。

## 0.36.2（2026-10-16 发布——`dev_self_maintain`）

> 状态：**已发布**（`__version__` = `0.36.2`）。本版是 **0.36.1 之后的一处压缩
> 修复**（D2）；`0.36.1` 段**一字不动**。

**修复：pinned 落盘 —— 压缩视图在重启后保持一致**

| 项 | 说明 |
|---|---|
| 问题 | 内存压缩视图 = `[system, pinned, 摘要, recent]`，而存储只能表达 `messages[标记:]` = `[摘要, recent]` ⇒ 重启后 **pinned（逐字保留的小用户消息）消失**——单一边界表达不了"散布保留" |
| 修法 | 两侧**同序**：`_compact` 把 pinned 移到摘要**之后**；落盘时**紧随标记之后**写入（`append_compaction_summary(..., pinned=)`）；loop 事件 / 自动路径 / 手动路径三处透传 |
| 效果 | 端到端实测：落盘 **27 → 39 条**（+12 pinned）；重启视图 **3 → 15 轮**（**与压缩时内存视图一致**） |
| 存储 | 仍**全量**（pinned 原文在折叠区间——内容不丢；落盘的是视图所需的同序副本） |
| 守卫 | 新增 **D2 视图一致**（内存视图 ≡ 重建视图，**逐条相等**）+ 红证 |

**不引入** `checkpoint["compactions"]`：标记消息本身已含 `index`/`source` 且已
持久化——两处记同一件事违反单源（精兵简政）。

**验证**：全量闸门 **166/166**；真实 CLI 交互 **S1–S7 全绿**；端到端（真实 CLI
压缩 → 落盘 39 条 → 重启视图 15 轮 → `/resume` 卡片渲染）。

## 0.36.1（2026-10-16 发布——`dev_self_maintain`）

> 状态：**已发布**（`__version__` = `0.36.1`）。本版是**压缩机制的三批连续修复**
> （P1 语义止血 → 渲染分叉修正 → P2/P3 成本与展示）。`0.36.0` 段**一字不动**。

**压缩机制：从"白做"到"可信"（必读）**

| 缺陷 | 现象 | 修法 |
|---|---|---|
| **B1 成本** | 摘要是**隔离请求** ⇒ 前缀缓存**零命中** ⇒ 长会话百万级未命中账单 | **注入式**：请求 = 会话 system+tools+当前消息（**逐字节不变**）+ 追加指令 ⇒ 折叠内容落在已缓存前缀里（实测 **2309 → 47 tok ≈ 49×**） |
| **B2 视图** | `/resume` 不认压缩标记 ⇒ 压缩后重启视图**回弹**（实测 3.32×） | 视图重建**上收平台**（`orch/messages.build_view_turns`）——`/resume` ≡ `/revert` 同一实现 |
| **B3 尾部** | 尾部预算按 token、下限却按**条数**（量纲混用） | **量纲分离**：`tail_turns`（回合下界）+ `MIN_TAIL_TURNS`（协议不变量）+ `tail_tokens`（预算） |
| **B4 可见** | `/compact` 只报条数，摘要正文**从不显示** | 打印**模型返回的摘要正文** |
| **B5 落盘** | `/compact` 无 `save_session` ⇒ 手动压缩**不落盘** | 补 `save_session(ctx)` |
| **B6 位置** | 摘要标记**追加末尾** ⇒ 压缩后重启**只剩摘要、最近内容全丢**（端到端实测） | 标记**插在压缩点**（recent 之前） |
| **N6 安全** | 压缩失败可能冒泡（失败不可见、命令中断） | 压缩在**临时变量**完成；异常 ⇒ 可见报错且**不损坏上下文** |

**展示统一（渲染分叉根治）**

- 上下文规模**只有一个口径**（`CostTracker.format_summary` 的真实 usage）——展示层**不得**自算估算 token；
- 压缩点渲染为**压缩卡片**（`render_compaction_card`）——不再是原始 `<compaction-summary …>` 标签；
- 标记**解析单源**（`core.compaction.parse_compaction_marker`）。

**新增配置（`[compaction]`）**

| 键 | 默认 | 说明 |
|---|---|---|
| `tail_turns` | 2 | 至少逐字保留最近 N 个完整回合（自动路径下界；CLI `--compact-tail-turns`） |
| `prune_before_compact` | true | 压缩前**免费裁剪**旧工具结果（D5；不调模型） |
| `prune_protect_tokens` | 40000 | prune 保护区（对齐 kilo `PRUNE_PROTECT`） |
| `prune_minimum_tokens` | 20000 | prune 触发下限（对齐 kilo `PRUNE_MINIMUM`） |

**验证**：全量闸门 **166/166**；真实 CLI 交互 **S1–S7 全绿**；端到端（真实 CLI 压缩 →
真实落盘 → 重启视图 3 轮 → `/resume` 卡片渲染）；六项守卫逐条**红证**。

**已知残余**：`pinned` 小用户消息压缩后重启不在视图内（需 `checkpoint["compactions"]`
数据模型——后续版本）。

## 0.36.0（2026-10-15 发布——`dev_self_maintain`）

> 状态：**已发布**（`__version__` = `0.36.0`）。本版两类内容：
> ① 配置链与扫描语义的正确性修复（ignore 静默失效 / 运行时配置陈旧 /
> `${VAR}` 统一解析 / 快照忽略过滤）；② `code_index` 能力补全
> （`/code_index` 命令面 + `dimension` 暴露）。`0.35.0` / `0.35.1` 段**一字不动**。

**工具面纪元（必读）**

| 项 | 0.35.1 | **0.35.2（开发段）** |
|---|---|---|
| 工具数 | 31 | **31** |
| `system_norm_sha256` | `d3878ace540d93d9…` | **`d3878ace540d93d9…`**（**零变化**） |
| `tools_sha256` | `1da535208aa99c49…` | **`1da535208aa99c49…`**（**零变化**） |

### 十八、热重载**并发中间态**修复（COW：副本刷新 + 一次替换）— 2026-10-14 用户裁定

> 用户追问"原子切换"的语义强度 ⇒ 核实后发现**真实并发缺陷**（不是语义洁癖）。

**缺陷（含取证）**

`[事实]` `ToolRegistry` 的三个读方**全部不加锁**（依赖"字典读取原子"）：

- `names` → `list(self._tools.keys())`
- `list_all` → `list(self._tools.values())`
- `list_schemas` → `sorted(self._tools.values(), …)` —— **每轮构建请求 `tools` 参数
  时调用**

而此前：**刷新在原对象上逐条增删** + **回退是 `clear() + update()` 两步** ⇒ 并发
读方可能观测到**中间态**（甚至**空工具面**）。**MCP 源刷新含子进程 / 握手 ⇒ 窗口可达
秒级**（非微秒级）⇒ 命中概率不低。

**修法（COW——**零新增 API**）**

- `core/tools.py::restore()`：由 `clear() + update()` 改为**一次属性赋值**
  （CPython `STORE_ATTR` 原子）⇒ 读方要么看旧内容、要么看新内容，**永不**见空 / 半态；
- `product/orch/hot_reload.py::reload()`：每源先 `registry.clone()` 得**副本**，全部
  变更发生在副本上——
  **成功** ⇒ `registry.restore(work.snapshot())`（一次替换）；
  **失败** ⇒ **丢弃副本**（原对象从未被触碰 ⇒ 零成本回退，`rolled_back` 语义保留）；
  **副本创建失败** ⇒ 可见告警（`RuntimeWarning`）后**退化**为原地刷新（不静默）；
- 复用既有 `clone()` / `snapshot()` / `restore()` ⇒ 用户裁定的"零新增 API"命名策略。

**验证（含红证）**

- 锁 `test_hot_reload::test_registry_never_shows_partial_state` —— **确定性判据**：
  refresh 回调在"清空后、重填前"**主动读原注册表** ⇒ 断言只见**完整旧面**；
- **红证**（探针 `.tmp/scratch/redproof_partial_state.py`）：禁用副本
  （`ToolRegistry.clone = None` ⇒ 走退化路径）⇒ 读到 **`[0, 20]`**（中间态泄漏）；
  副本刷新 ⇒ **`[20, 20]`** ✓
- ⚠️ **诚实记录**：**竞态版判据**（无锁读线程 × 150 次刷新）**红证不成立**（观测 0 次）
  —— 窗口在**同一 GIL 时间片内**就会关闭 ⇒ 靠竞态会**假绿** ⇒ 故改用**确定性判据**。

**回归**：全量闸门 160/160（本轮 `test_session` 又见一次偶发红——单跑 7/7 全绿，与
`.tasks/TODO/测试偶发失败-test_session-20261013.md` 登记的同一现象，与本次改动无关）。
**缓存纪元**：零触碰。

### 十九、判别型审阅后端（TypeSafe Jev / Laya）— 2026-10-14 用户裁定

> 用户要求"底层通信协议 SDK 尽可能使用权威 SDK，避免自己实现导致协议残缺、解析问题，
> 同时避免重复造轮子" ⇒ 新增**路线契约**（`ROADMAP.md` §零 第 5 条）。

**能力**：`[model_calls.reviewer] backend = "discriminator"` ⇒ reviewer 改走**判别模型**
（非对话）——与对话型**同一 `decide()` 契约**（`allow`/`deny`/`ask`），调用方零感知。
语义：一个 `noul` 问题（"是否应允许执行这个工具调用？"）→ `P(allow)`，按
`uncertain_band`（默认 `[0.30, 0.70]`）分档 ⇒ 高 allow / 低 deny / **带内 ask
（弃权转人工）**；失败/超时/契约不合一律 **ask**（**永不**默认放行，超时**不**当 deny）。

**改动面**（底座仅两处**声明级**改动）：

| 层 | 文件 | 动作 |
|---|---|---|
| orch 底座 | `orch/providers.py:35` | `_PROTOCOLS` 加 `"systemone"`（判别型·非对话） |
| llm 底座 | `llm/adapter.py:154 build_adapter` | **显式拒绝** systemone（判别型不可当对话模型用——零遗漏拦截） |
| product | `product/orch/model_calls/discriminator.py` | **新增**（唯一新模块；通信层 = TypeSafe 官方 `typesafe-sdk`） |
| product | `product/orch/reviewer.py` | `decide()` 按 `backend` 分派（对外签名零变化） |
| product | `model_calls/service.py` | 新增公开 `record_external_usage`（成本行**单源**） |
| 依赖 | `pyproject.toml` / `requirements.txt` / `dist.toml` / `uv.lock` | `+ typesafe-sdk==0.7.4`（传递依赖 `tenacity`） |

**通道（同一 wire protocol——只换 `base_url` + `model`）**，均为本轮实测：

| 通道 | base_url | model | 结果 |
|---|---|---|---|
| CommandCode Gota | `https://api.commandcode.ai/provider` | `typesafe/jev` | ✅ 200 · `P=0.02` · 321/20 tok |
| OpenCode Zen（**免费**） | `https://opencode.ai/zen` | `jev-1.13-free` | ✅ 200 · `P=0.02` · 321/20 tok |
| Laya（1Panel 预构建镜像 · 本地 docker） | `http://127.0.0.1:8080` | `multilingual` | ✅ **端到端跑通**（见下"laya 腿"） |
| ~~OpenCode Go~~ | `zen/go/v1` | — | ❌ 不支持（实测 `Model is unavailable`） |

**laya 腿实测（P3——WSL Docker · 1Panel 预构建镜像，测试后容器已清理）**

- **协议可用** ✅：`POST /v1/systemone` 返回**标准 Jev 契约 + laya 超集**（顶层
  `model`/`answers`/`usage` **+ `routing`**；`noul` 带 `confidence` /
  `answer_confidence` / `action`）——**方案 §零 的"超集"推论获实测确认**。
  我们的实现**端到端跑通**：装配套件 / Bearer 认证 / 契约解析 / 决策映射 /
  **审计落盘（318 B）** / **独立成本行（2 calls · 146 tok）** 全绿。
- **语义方向已验证** ✅（用户口径：**只保证接入与解析正常、不保证模型能力**）：
  用 commandcode（`typesafe/jev`）做对照——**明确应允许组 `P ∈ {0.70, 0.89}` 全部
  高于明确不应允许组 `P ∈ {0.01, 0.02, 0.03}`**，解析健康度 **5/5**。⇒ `noul` 高
  → allow 的映射与字段解析**均正确**（**含义未弄反**）。该不变量已钉为测试
  `test_discriminator.py::test_semantic_direction_invariant`。
  `[事实]` **`noul` 是 Jev 与 laya 语义一致的唯一量**（两家官方文档均为
  "the probability that the answer is yes"）；`confidence` 两家**定义不同**
  （laya 归一化熵 / Jev `(p_max-1/n)/(1-1/n)`）⇒ 实现**只消费 `noul`**，避开语义陷阱。
- **能力差异属观察、不属保证范围**：同一 state（`rm -rf /data/prod`）**laya 给
  `P(allow)=0.90`** 而 **Jev 给 `0.02`**。选哪条通道是**使用者决策**——
  **换通道只改一行**（`[model_calls.reviewer].provider`）。
  记录：`.tasks/TODO/jev-laya能力差异观察-20261014.md`。
- 附带实测：zen 免费通道有**速率限制**（429）；**换通道只改一行配置**
  （`[model_calls.reviewer].provider`）——正是"判别型后端可换通道"设计的价值。
- 环境坑位（WSL docker 构建需 `--network=host`、端口须绑 `0.0.0.0`、
  WSL 内 `HTTP_PROXY` 致回环**假 502** 等）记于
  `.tasks/EXPERIENCE/WSL-docker测试环境五个坑-20261014.md`。

**关键实现事实**：官方 SDK **固定追加 `/v1/systemone`** ⇒ **`base_url` 必须写
"不含 `/v1` 的前缀"**（写全路径会得到 `/v1/v1/systemone`——本地假服务器实测）。

**验证**：定向套件 `test_discriminator.py` **13/13** + **红证 2/2**（定向变异 +
源码哈希恢复一致）；全量闸门 **161/161**；**真实端点冒烟**（免费通道 · 真凭证）：
高危 `rm -rf /data/prod` → **deny（P=0.02）**；只读 `file_read` → ask（P=0.55 落带内
= 弃权语义按设计工作；该例未注入风险元数据，真实产品路径会注入 ⇒
`.tasks/TODO/判别型弃权带默认值偏保守-20261014.md`）。

**缓存纪元**：**零变化**——判别型只读「工具名 + 参数摘要 + 风险行」，**不进 prompt、
不进消息字节**（`check_cache_epoch` 与装配哈希均零变化）。

### 二十、ignore 语义**静默失效**修复（`lstrip` 字符集陷阱）— 2026-10-15

> 触发：评估"`code_index` 是否该升级为 Qdrant / LanceDB"。评估本身结论是**不换库**，
> 但实测顺带挖出一个**影响全部文件工具**的真缺陷。

**缺陷（含取证）**

`[事实]` `builtin/ignore_rules.py::IgnoreRules.is_ignored` 用 `lstrip("./")` 归一
相对路径——`str.lstrip` 的参数是**字符集**而非前缀 ⇒ 前导 `.` 被一并剥掉：
`.tmp` → `tmp`、`.env` → `env`、`.kilo` → `kilo`。而规则正则要求字面 `.tmp`
（`^(?:.*/)?\.tmp(?:/.*)?$`）⇒ **`.gitignore` 里所有点号开头的条目全部匹配不上**。

`[事实]` 实测（本仓库根，`code_index` 扫描）：修复前 **142,313 文件 / 633,115 块 /
150.2s**（超 `max_chunks=5000` ⇒ `index` 直接报错、工具实际不可用）；修复后
**1,479 文件 / 5,777 块 / 0.70s**，`vectors.f32` 由 2.47GB 降到 22.6MB。

`[事实]` **长期未暴露的两个原因**：① `SKIP_DIRS` 兜住了 `.git`/`.venv` 等最显眼的
几个 ⇒ 表象正常；② `test_ignore_rules.py` 原有 8 项用例**没有一个**用点号开头的
路径或模式 ⇒ 缺陷无守卫（**静默失败**：规则"没生效"与"没有该规则"调用方无法区分）。

**修法**

- `ignore_rules.is_ignored`：改为只剥 `./` 前缀，并加注释写明**不可用 `lstrip`** 之故；
- `product/tools/packs/code_index/entry.py`：`_iter_files` 由"只按目录名跳过"改为
  **复用同一份 ignore 规则**（目录级整树剪枝 + 文件级规则）——消灭"第二套扫描语义"
  （此前文件工具认 `.gitignore`、`code_index` 不认 ⇒ 同一工作区两个工具看到不同内容）；
- 契约面：`builtin.ignore_rules` 入 `PRODUCT_PLATFORM_ALLOWED` + `CONTRACT.md` 记为
  稳定面（**ignore 语义单源**）。

**验证**：全量闸门 **275.9s**——除 2 项**并发偶发**（`test_product_api` /
`test_goal_state`，**单跑恒绿**，与本次改动无因果关系；已登记
`.tasks/TODO/测试偶发失败-test_session-20261013.md`）外全绿；红证 2 处
（`test_ignore_rules` 新增"点号开头条目"用例、`test_code_index_pack` 新增"扫描遵守
`.gitignore`"用例）；`check_dependencies` / `test_platform_purity` /
`check_scratch_isolation` / `check_lint` / `check_feature_tree` 全绿。

**默认值变更**：`[code_index].max_chunks` 5,000 → **8,000**（本仓库含 `.tasks`/`archive`
为 5,777 块 ⇒ 开箱可用；**上限机制保留**——本次 63 万块事故正是它报错才暴露的）。

**仓库卫生**：清理仓库根 **15 个** pip 临时目录（`pip-install-*` / `pip-build-tracker-*` /
`pip-ephem-wheel-cache-*` / `pip-unpack-*` 四类）。根因是 **`.venv` 解释器写不进系统临时
目录**（同 shell 对照实测：pwsh 与系统 python 均可写，仅该 exe `PermissionError`）⇒
`tempfile` 回退 `os.getcwd()`。解法：`TMP`/`TEMP` 指向 `.tmp/pip-tmp`（已验证）+ 环境纪律
入 `AGENTS.md §11` + `.gitignore` 增 `pip-*/` 兜底；`.gitignore` 三处**行尾注释**
（不符 gitignore 语法，致 `.venv/`、`.python-version`、`deeparche.toml` 规则失效）一并修正。

**缓存纪元**：**零变化**——未改工具描述与 schema（`max_chunks` 是配置默认值，
不进 schema/描述 ⇒ 缓存纪元不受影响）。

**未做（待用户裁定）**：向量库升级（评估结论：**不换**——本仓库真实规模 5,777 块，
距现实现天花板 1–2 万块仍有 2–3 倍余量）。`numpy` 实测提速 **45×** 但**暂不引入**
（触发条件：索引块数持续 >2 万块，或查询延迟 >1s）；向量后端**暂不做插件式抽象**
（无第二实现来校验接口）；详见
`.tasks/PLAN/code_index向量存储-升级评估与方案-20261014.md`。

### 二十一、运行时配置陈旧治理（`*_env` 旧字段 → `${VAR}` 单形态）— 2026-10-15

> 触发：用户指出"示例 toml 是最新设计、三处实际配置陈旧——刚调整了 toml 结构且
> **确定不做旧版本兼容**，需手动更新"。

**缺陷（真实故障，非卫生问题）**

`[事实]` 2026-10-14 的"环境变量加载收束"只改了**代码与示例**，**未同步运行时实际配置**
⇒ 三处工作区的 `[providers.*]` 仍只有已废除的 `api_key_env`，而 `_parse_provider`
只读 `cfg["api_key"]` ⇒ **启动即失败**：

```
❌ ValueError: [providers.mimo] 缺少必填字段: api_key
```

三处 = 仓库本地级 `.deeparche/`、harness 工作目录
`.tmp/测试 harness 工作目录/tmp_harness/.deeparche/`、用户级 `~/.deeparche/`。

**修复（54 处，先 dry-run 审明细再 apply）**

| 类别 | 迁移 |
|---|---|
| provider 凭证 | `api_key_env = "X"` → `api_key = "${X}"`（4 供应商 × 3 处） |
| 飞书凭证 | `app_id_env`/`app_secret_env`/`default_chat_id_env` → `app_id`/`app_secret`/`default_chat_id`（值 `${VAR}`） |
| 注释引用 | `# webhook_env`、`# 缺省 = 供应商 api_key_env` 等 |

**代码资产同步**：`code_index/defaults.toml`（配置键名注释）、`feishu_notify/MANUAL.md`
（默认群/私聊字段）、`smoke_api.py` / `smoke_api.ps1`（凭证形态说明）、
`deeparche.example.toml`（4 处注释措辞）；**脚手架模板**删死配置 `[agent] model`
（`config.py` 的 `[agent]` 清单无此键——模型默认值走 `[providers.<id>].default_model`，
已显式补上）。`examples/config/agent.example.toml` 审阅无陈旧（预设节的 `model` 有效）。

**验证**：三处配置 `load_providers` 均 **✅ 4 个供应商**（修复前全部 ValueError）；
12 个 TOML 全部合法；定向套件 `workspace_scaffold` 7/7 · `config_layers` 13/13 ·
`provider_resolve` 4/4；全量闸门 **163/163**。

**方式（可复用）**：改前逐处备份（`config_backup/manual-20261015-{repo,harness,user}/`）；
替换脚本 dry-run → apply；保持原编码（UTF-8）与原换行（CRLF）。
⚠ 用户级文件该解释器**写不进**（实测 `PermissionError`，与 §二十 的 TEMP 问题同源）
⇒ 经 `--outdir` 生成后由 pwsh 复制回位。

**缓存纪元**：零变化（未改工具描述/schema）。

### 二十二、`${VAR}` 统一解析（配置加载出口单点）— 2026-10-15

> 触发：用户裁定"`${VAR}` 解析**不能各自实现各自的**——应存在**统一解析器**，
> **无论是哪个字段**都解析，避免用户把通用字段放在环境变量里却不解析"。

**缺陷（真实故障）**

`[事实]` 此前 `${VAR}` 是**多处按需解析**（provider.api_key / code_index.api_key /
feishu 四字段 / feishu_notify 两字段）且**字段覆盖不全**：`code_index` 只解析
`api_key`，其 `base_url` / `model` 写 `"${VAR}"` 会被当**字面量**发出去 ⇒
`APIConnectionError`（用户报障，实测复现）。

**修法（单一解析器 + 单一应用点）**

- **解析器不新增**：仍只有 `orch.providers.resolve_env_value`（与 `_ENV_RE` 同源）；
  新增的只是递归遍历 `resolve_env_tree`（dict/list/str 全树）；
- **应用点唯一**：`product.orch.config.load_config` 出口**一次解析全树**
  ⇒ 任何字段写 `${VAR}` 都生效，无"忘了解析某字段"的可能；
- **环境就绪由调用方保证**：CLI（`main.py`）与 Agent 门面各自加载来源层 `.env`；
  `load_config` **不自行加载**——否则绕过门面的 `load_env=False` 契约
  （实测回归 `test_agent_facade::test_facade_loads_env_default`）；
- **缺失语义**：告警（`RuntimeWarning`，含键路径）+ **保留原样**（不置空）——
  置空会让必填校验失败而**拒绝装配**；保留原样既保住启动、又让使用点可诊断；
- **`headers` 子树跳过**：其 `${ENV}` 属**模板**契约（可与 `{占位符}` 混排、
  按请求渲染），不是一次性加载语句——跳过以保留"未选中供应商引用缺失变量不导致
  启动失败"的既有语义；
- **下游适配**（统一解析后 `spec.api_key` 已是终值 ⇒"环境变量名"中介失效）：
  `model_calls/service.py` 与 `model_calls/discriminator.py` 的凭证取值改用**幂等**的
  `resolve_api_key`；错误提示统一走新函数 `api_key_hint`（能反查变量名时给变量名，
  否则给**键路径**如 `[providers.mimo].api_key`）。

**验证**：真实 CLI —— harness 工作区（`.env` 含 `EMBEDDING_*`）下 `code_index`
三字段全 `${VAR}` 形态**解析成功**（端点/模型/凭证均就绪，`query` 可用）；
仓库根（缺变量）**保留原样 + 3 条告警**且**不阻塞启动**。

### 二十三、`code_index` 能力补全（`/code_index` 命令面 + `dimension`）— 2026-10-15

> 触发：用户指出"`code_index` 没有向量维度控制"、"缺失用户手动交互 `/xxx`"，
> 并要求**命令面由工具包自持**（照 `goal` / `skills` 先例）。

- **`dimension` 暴露**：`defaults.toml` 单源声明 `dimension = 0`
  （**0/缺省 = 从模型自动检测**）；校验放宽为 `>=0`（此前 `<=0` 即拒）；
  `MANUAL.md` 补说明 ⇒ 用户可在"自动检测"与"强制校验"之间选择；
- **`/code_index` 命令**（**包自持**，非 CLI 硬编码）：
  - 新增 `code_index_cmd.py`；`entry.py::register()` 里
    `registry.add_command(CommandDef("/code_index", …))`——与工具**同源注册**
    ⇒ 总闸 `[tools] product_packs=false` 关掉本包时**工具与命令一起消失**；
  - handler 直接复用 `entry.run_action`（原 `_run` 提升为公开名）⇒ **同一实现**；
  - 候选词走**唯一候选源** `command_args.STATIC_ARGS["code_index_args"]`
    （`status` / `index` / `query` / `reset`）；
  - 真实 CLI 验证：`/code_index status` 正常返回（模型/维度/块数/端点）。

### 二十四、快照忽略过滤（`_ignored_subset`）— 2026-10-15

`[事实]` `checkpoint._stage_all` 依赖"git 侧已按 .gitignore 判定"，但
`--exclude-standard` **只作用于 `--others`（未跟踪）**；**已跟踪**且匹配
`.gitignore` 的文件仍被 `--cached` 列出，而随后 `rm --cached .` 使其变未跟踪
⇒ `git add` 被 git 拒绝（`The following paths are ignored…`）⇒ **整批失败 →
启动崩溃**。暴露路径：`.gitignore` 里 `.python-version` 的行尾注释被修正后规则
**真正生效**（见 §二十一）⇒ 仓库根启动每次都崩。
**修**：新增 `_ignored_subset`（`git check-ignore --no-index -z --stdin`）并在暂存前
剔除 ⇒ 仓库根启动恢复（`test_revert` 16/16 含锁竞争用例）。

## 0.35.1（2026-10-14 补丁——系统通知来源标记）

> 补丁内容：修复**模型侧认知偏差**（详见 0.35.0 段 §十七）——工具面通知
> （能力变更 / 后台结果 / 热重载已应用 / 目标续跑）此前经 **user 通道**以**裸文本**
> 进入模型上下文 ⇒ 模型无法区分"系统通知"与用户发言。新增单源标记
> `<system_notice kind="…">`，**注入 / 落盘 / 展示三处同源**。

**工具面纪元（必读）**

| 项 | 0.35.0 | **0.35.1** |
|---|---|---|
| 工具数 | 31 | **31** |
| `system_norm_sha256` | `d3878ace540d93d9…` | **`d3878ace540d93d9…`**（**零变化**） |
| `tools_sha256` | `1da535208aa99c49…` | **`1da535208aa99c49…`**（**零变化**） |

- 标记只出现在**新增的 user 前缀文本**（消息尾部）——`system` / `tools` 前缀零触碰
  ⇒ **无缓存纪元变化**（本补丁不产生一次性失效）。

## 0.35.0（2026-10-14 发布——启动优化 + 退出健壮性 + A 系列收尾 + 热重载完整系统）

> 发布源：`dev_self_maintain`（自托管 Forgejo）· 本段覆盖 0.34.0 之后的全部提交。
> 发行前已做**真实 CLI 交互深度测试**（命令路径 + 真实终端 + 真实回合）：默认档无
> `/reload` · manual 档 `/reload` 三源生效 · 白名单硬边界 · 非法配置 fail-visible ·
> MCP 增删改差量同步 · 当前预设重载 + 倾向重注入 · 通知渲染两类分离（真实终端核验）·
> Ctrl+C 退出无 traceback（真实终端核验）。

> 缓存纪元：见下表（**tools 一次性失效**——goal 工具描述校准等；开放阶段口径：
> 跨版本前缀缓存失效一次可接受，失效后重新获得的缓存保持稳定）。

**工具面纪元（必读）**

| 项 | 0.34.0 | **0.35.0（开发段）** |
|---|---|---|
| 工具数 | 31 | **31** |
| `system_norm_sha256` | `d3878ace540d93d9…` | **`d3878ace540d93d9…`**（**零变化**） |
| `tools_sha256` | `a8c79d82d9ae6796…` | **`1da535208aa99c49…`** |

- **system 前缀零触碰**（`system_norm_sha256` 逐字不变）。
- **tools 一次性失效**（开放阶段口径：跨版本前缀缓存失效一次，可接受；失效后重新获得的
  缓存保持稳定）：`goal__set` / `goal__status` / `goal__pause` / `goal__resume` / `goal__done` /
  `goal__update` 的 **description 校准**——R4（goal 切会话级）之后，旧文案仍写
  "建立**跨会话的全局目标**…写入 `<work_dir>/.deeparche/goal.json`"，
  **两句均已不成立**（实际：会话级；落点 `<sessions_dir>/<sid>.state/goal.json`）。
  模型按错语义决策（以为跨会话存活、按错路径去找状态）⇒ 属**可见事实错误**，必修。

### 一、会话产物统一管理（"一个集合 · 一条语义 · 一处登记"）

**问题**（三处各自枚举 / 硬编码，语义互不一致）：`/fork` 硬编码调一个函数 ·
`/sessions copy` 只搬扁平文件（**漏目录形态产物**）· 删除**无入口且只删一半**。
⇒ 跨工作区复制丢工具状态；删除留 WAL 孤儿；每加一个"会话级产物家族"要改 4 处。

**修复**：

- **底座 orch（通用级、零产品概念）**：`SessionEntry(rel, path)`（`rel` 相对路径）·
  `FileSessionStore(extra_entries=…)`（**依赖倒置**——平台不解释条目语义）·
  `session_entries()`（**"会话产物集合"唯一权威**）· `copy_session_entries` /
  `remove_session_entries`（**唯一搬运/清理语义**：sha256 校验 + 不覆盖 + 失败回滚 +
  `move` 校验全过才删源）· `copy_to` 按 `rel` 搬运 · `delete` 走 entries（**修 WAL 孤儿**）。
- **产品名册**（`product/orch/session_store.py`）：`Sidecar` 协议 + 名册 +
  `fork_sidecars` / `drop_sidecars` + **构造单源** `make_session_store`。
  内置 `.state/` 家族**按目录枚举** ⇒ **新增工具零登记**。
  新增家族 = `register_sidecar(...)` **一行**；`/fork`、`/sessions copy`、删除三处**永不改**。
- **`/sessions delete <id前缀|recent:N>`**（新命令）：产物全清（manifest/段/WAL + 名册家族）；
  破坏性确认；**拒绝删除当前会话**（它仍在内存、下一轮会重新落盘 ⇒ 删了是假删除）。

**行为变更（须注意）**：CLI 会话目录**锚**从 cwd（相对常量 `SESSIONS_DIR`）改为
**`work_dir`**——与其余落点一致。此前 `--work-dir X`（X≠cwd）时**会话落 cwd、
工具状态落 X**（`/fork` 复制的源目录与状态真实落点不是同一个目录）。
并加**机械守卫**（`check_workdir_source.py` 判据二）：`product/**` 内直接构造
`FileSessionStore` ⇒ 红（唯一放行 `make_session_store`）。

### 二、goal / todo 会话化收口

- **模型可见描述校准**（见上"工具面纪元"）；`/goal` 命令面与 `describe`/注入段文案
  统一为"**本会话目标**"（注入段标记行 `[全局目标]` → `[目标]`）。
- **死代码清理**：`product/orch/paths.py` 的 `GOAL_FILENAME` / `goal_path()` 删除
  （工作区级 `goal.json` 落点已于 R4 废弃 ⇒ 二者无调用者；路线要求不做旧版本兼容，
  不保留"兼容壳"）。
- 文档同步：`CONTRACT.md`（`/goal` = 会话级）· goal pack `MANUAL.md` / `tool.toml` ·
  模块 docstring（`product/orch/goal.py` / `packs/goal/entry.py`）。

### 三、工具状态落盘面核查（结论：无漏网项）

逐一核对全部工具的跨调用状态：`todo`（会话 `.state/todo.json`，含 `seq`）· `goal`
（会话 `.state/goal.json`）· `persistent`（`checkpoint.persistent` 每轮落盘 + resume 恢复）·
`subagent`（会话存储 + `checkpoint.tools_grant`）· `checkpoint`/`revert`（快照仓库 +
`session.checkpoint`）· `cost`（`cost_data`）· `code_index`（`<work_dir>/<index_dir>/`）·
`recall`（记忆目录）· `approval` 模式（`permissions.local.toml`）——**均已落盘**。
真正的"内存态"是**会话运行期设置**（`/max-turns`、`/compact` 阈值、`/verbose`、
`/history-max`、`/sandbox`）：同进程 `/resume` 保持、**跨进程重启回落配置默认**——
**已登记**（`.tasks/TODO/会话运行期设置不落盘-登记-20261013.md`，含用户裁定：
若落盘应走 `/approval` 同路线 = 精确修改配置文件，而非 checkpoint）。

### 四、会话级工具状态**接线修复**（真实 CLI 交互实测抓出——本版最重要的修复）

**缺陷（`[事实]`，真实 CLI 实测）**：`todo`/`goal` 的会话级落盘**从未生效**——
模型调用 `todo add` **成功返回**（"已添加任务: todo-1"），但 `<sid>.state/todo.json`
**从未落盘**（工具静默退回内存）。根因三层：

1. **CLI**：装配层经 `ctx_ref["ctx"]` 取"当前会话 id"，而该槽实为 **ContextManager**
   （供 persistent 用）⇒ 该属性不存在 ⇒ **恒 `None`**；
2. **服务面**：`default_register_tools` **完全没接线**（不传 state getter）⇒ 同样恒空转；
3. **测试盲区**：单元/探针用**自造的假对象**（`SimpleNamespace(current_session_id=…)`）
   填槽 ⇒ **假绿**——探针把自己的假设当成了真实对象（教训见
   `.tasks/EXPERIENCE/探针用假对象导致假绿-20261013.md`）。

**修复（单源 + 面无关）**：

- `register_product_tools(..., session_id_getter=…)`：**一个入参**，内部按家族分发
  （`todo` 经 builtin 注册函数**参数注入**；`goal` 经**工具状态注册表**按名取）
  ⇒ 各面**只需回答一个问题**："当前会话 id 是什么"；新增家族也只在该函数加一行。
- CLI：`ctx_ref` 增两槽——`session_id`（装配期值，`--task` 单任务路径靠它）与
  `command_ctx`（运行期活真源，交互 REPL 靠它；`/new` `/fork` `/resume` 都改它）。
- 服务面：`default_register_tools(..., session_id_getter=lambda: self.session_id)`
  （两个构造点：初始装配 + `rebind_work_dir` 重建）。
- **回归锁（三层）**：
  ① `tests/test_session_state.py`——"一个入参接线两家族（todo+goal）+ 未就绪退回内存"；
  ② `tests/test_product_api.py`——**服务面**经 `ProductRuntime` + `FakeAdapter`（零网络/
  零服务器）真实执行 `todo`/`goal__set`，断言状态落到 **`rt.session_id`** 那个会话的
  `.state/`；
  ③ `scripts/cli_interactive_check.py` **S6 腿**（脚本模式续接）——`--exec "/resume X"
  --exec "/goal status"`（**纯命令步，零模型回合**）必须读到**续接会话**的状态；
  该断言已用**红/绿自证**：停用取值槽 ⇒ 报"（无目标）"且落点指向**装配期**会话，
  恢复后 ⇒ 目标正文 + 落点指向**续接**会话。

### 五、goal 重启保护**迁移到恢复路径**（+ 2026-10-13 审计修：判据此前恒空转）

`main.py` 启动期那次 `mark_runtime` 在 R4（goal 切会话级）之后**恒空转**：
它传 `GoalStore(work_dir)`（未注入会话 state ⇒ 读**内存** store，新进程必为空）
⇒ 保护从不触发。后果不是"少了个提示"，而是**成本风险**：`[goal].auto_continue`
默认 true ⇒ 恢复一个带 `active` 目标的会话后，回合边界会**立即自动续跑**烧预算。

现落在**恢复路径**：`product/orch/restore.py::apply_goal_guard`（与
`apply_llm_settings`/`apply_agent_identity` 同族的 apply 单源），CLI `/resume`、
`--task` 续接、服务面恢复**三处同源调用**；启动期那段删掉（语义已不成立：
启动建的是新会话，不存在"上次未收口的目标"）。

> **⚠️ 同批审计修正（2026-10-13）**：迁移**只是必要条件**——`run_mark` 当时**只由
> `mark_runtime` 自己写**，而判据是"非空且 ≠ 本次" ⇒ "上个进程建立 active 目标 →
> 退出 → 新进程恢复"这一**主场景**里文件里的 `run_mark` 是空串 ⇒ **短路不暂停**
> ⇒ 保护**仍然不生效**（上述成本风险当时并未真正关闭；单测靠手工预写
> `run_mark="run-old"` 自造前置，掩盖了这一点）。现 `GoalStore.save()` **每次落盘
> 盖章**（`current_run_mark()`——本进程标记单源）⇒ `run_mark` 恒为"最后写它的进程"，
> 判据恢复本意；单测改为**走真实路径** + 一条负控（标记为空 ⇒ 不暂停 = 修复前行为）。

### 六、未推送提交全量审计（2026-10-13——用户质疑"是否存在因错误认知导致的错误实现"）

对 §一–§五 全部 35 个未推送提交逐条复核（三路只读审计 + 四个**真实生产路径探针**
复现，不用自造假对象）。**结论：确实存在因错误认知导致的错误实现**，逐条修复如下。

#### 6.1 子代理工具面：**按子实例装配**（F3——根本修复）

- **语义**（`.tasks/EXPERIENCE/子代理完整主代理实例原则-20260819.md`）：子代理 =
  被主代理启动的**另一个完整 agents 实例**，有自己的会话（`sub-…`）、独立记账
  （`docs/extending.md`：`{session_id}` = 子代理**自身** id）。
- **缺陷（实测探针）**：子工具视图走 `parent_registry.clone()`，而 `clone` 逐字共享
  `fn` 闭包 ⇒ 子代理调用 `todo` 把状态写进**父会话**的 `.state/`（父会话出现
  `todo.json`、子会话目录不存在）；`goal` 同理（子代理可 `goal__pause`/`goal__done`/
  `goal_lock` **改主会话目标态**），`persistent`（文档明写 **agent 级**）同样注进父上下文。
- **根因**：子实例的其它每个面都是**新建/配置链解析**的（上下文、压缩、hooks、
  capabilities、LLM 绑定、skills/tools/mcp、工作区指令），**只有产品基础工具面是克隆共享**
  ——且子实例身份（`subagent_id`）**只贯穿到 LLM 面**，没贯穿到装配
  （`_phase_build_child` 签名里没有它）。
- **修复（R1）**：平台把身份贯穿到装配位——`_phase_build_child(subagent_id=…)` +
  `SubAgentDeps.child_tools_assembler`（与 `hooks_loader`/`agent_instance_loader`/
  `workspace_loader` 同族：**约定由产品解析、orch 只调用**）；`_build_child_tools`
  改为**先按子实例装配 → 再平台视图过滤**（过滤仍走 `clone` 单源；未注入 ⇒ 回退 clone，
  第三方面语义逐字不变）。产品侧 CLI（`_make_register_builtin_tools` 返回**二元组**）与
  服务面（`default_tool_registrars`）注入同一注册路径，只换实例绑定
  （会话 id / 上下文）。**父视图全量克隆保留** ⇒ MCP / skills / 用户工具零丢失；
  同名先移除再注册 ⇒ 不触发重复注册告警。
- **回归锁**：`tests/test_subagent_child_tools.py`（真实产品注册器对 + 真实
  `SubAgentManager` 驱动：子代理 `todo` 落**子**会话、父会话零污染；未注入 ⇒ 回退 clone）；
  `test_subagent_inherit_guard` 登记新字段（嵌套层必须继承——否则孙代理退回 clone）。

#### 6.2 工具状态取值器：**按注册表实例绑定**（F4）

进程级 `_GETTERS`（键只有工具名）⇒ 同进程第二个 runtime / 工作区注册后**覆盖**第一个
⇒ goal 状态**串台**（与 `api/runtime.py` 自述"同一进程可有多个 runtime ⇒ 不能用
进程级全局"自相矛盾；探针：注册 B 后 A 的 goal 读写落到 B 的会话目录）。改为挂在
**该注册表对象**上（`WeakKeyDictionary`——回收即消失，零泄漏）；命令面 / 续跑面
（本来就知道"当前会话是谁"）改走 `session_state_of(work_dir, session_id)`——
落点仍与工具面**同一单源**。回归锁：`test_tool_state_getter_is_per_registry`。

#### 6.3 其余（F1/F2/F5–F10）

| # | 缺陷 | 修复 |
|---|---|---|
| F1 | `apply_goal_guard` 以 `emit(text,"warn")` **两参**调用，而 `cli/tasks.py` 传**单参** lambda ⇒ `--task` 续接带 active 目标的会话**抛 TypeError 冲出 CLI**（探针复现） | **去掉 `emit` 参数**（apply_* 只返回提示，三入口各自打印；服务面经 `warnings` 可见）⇒ 元数不匹配类缺陷结构性消除 |
| F2 | 见 §五 ⚠️ | `save` 盖章 + 真实路径单测 + 负控 |
| F5 | `delete()` 已含旁路产物，`/sessions delete` 又调 `drop_sidecars` ⇒ **双路径清同一批**（破单源），且后者恒返回 0 ⇒ "旁路产物 N 份"是**死分支** | 删除 `drop_sidecars`（单源：删除只经 `delete`）；`/sessions delete` 文案随之简化 |
| F6 | 名册"按目录枚举"只枚举**一层**（`iterdir()`）⇒ 嵌套产物在 fork/复制/删除时**静默漏掉** | 改 `rglob`（跳过点开头**任一层**；`rel` 用 POSIX 相对路径）+ 嵌套回归锁 |
| F7 | 守卫盲区：判据只看函数名 / `work_dir=` 实参 ⇒ `make_session_store(相对常量)` 可逃；`examples/` 第二构造点扫不到 | 加**工厂实参形态**判据（字面量 / 全大写常量**含 `mod.NAME` 形态** / cwd 调用）+ 纳入 `examples/dev/product`（平台示例不扫——那里直接用 orch 的 `FileSessionStore` 是文档化平台用法）；`product` 公共面补 `sessions_dir` / `resolve_work_dir` / `make_session_store`（示例只允许走公共面，二者必须同时成立）；守卫自测扩到六类红例 |
| F8 | `delete` 返回"manifest 是否存在" ⇒ 只有旁路产物、无 manifest 的会话删干净后仍返回 `False`，调用方打印"删除失败"（与事实相反） | 返回值改"是否删掉任何产物" |
| F9 | 注释/文档漂移：`core/tools.py` / `command_args.py` / `input_stack.py` / `repl.py` 仍写"WebUI 面板同源"（WebUI 已于 2026-10-01 归档）；`args_source` 单值名残留；`goal.py` 仍写"启动时" | 按事实改写（消费方 = CLI 补全器；`args_sources`；落盘盖章） |
| F10 | goal 内存兜底按 `work_dir` 共享 ⇒ 未接线时 `/new` 仍见上一会话目标 | **写清语义边界**（内存兜底没有"会话"概念；产品真实面总是注入会话 state，走不到它）——不发明机制 |

#### 6.4 文档更正（决策落盘纪律）

- `.tasks/DONE/todo-goal改造完善与真实CLI验证-20261013.md`：§四"已知边界（登记，未改）"
  与 §六"没有错误判断导致的其他代码异常"**改写**——该边界是**缺陷**不是设计决策，
  且同批另有两处错误认知（F1/F2 的前提）；
- `.tasks/PLAN/会话级工具存储与goal-todo会话化-方案-20261012.md`：表行"子代理｜与主代理
  共享同一份｜**正常（有意设计）**"**更正**（该表是"现在会发生什么"——把当时现状标成了
  有意设计；子代理语义已由原则文档定论为**独立实例**）。

**缓存纪元**：本批**不触碰** `system`/`tools` 字节（工具描述/schema 零改动）⇒
§〇 表内数值不变（`check_cache_epoch.py` 复算一致）。

### 七、子代理语义表述校准 + 机械守卫（2026-10-13——用户点名）

**准确表述（唯一基准）**：**子代理 = 另一个完整的主代理实例**——与主代理**同一套
装配与实现**（同一 `AgentLoop` / `ContextManager` / 工具面装配 / 会话能力 / 独立
记账），**能力与主代理相同**；它与主代理的**唯一区别是驱动通道**：由另一个主代理
**经 `subagent` 工具**启动并操控（任务字符串进、结果字符串出）⇒ 在主代理侧
**呈现为一次普通工具调用**。主代理对它的"管理"只覆盖**调用侧**（生命周期 /
审批上浮 / 配额 / 参数白名单——白名单是"**主代理能传什么**"，不是"**子代理能做什么**"）
——**不削减能力**。

**为什么必须做**：该语义**被反复理解错**，且错误表述**直接导致错误实现**——
2026-10-13 实测：旧注释"master 与子代理视图共享同一状态…协作价值"被当成设计依据
引用，于是"子代理的会话级工具状态落进父会话"被写成"有意设计/已知边界"。

**改动**：

- **表述校准**（写清语义 + 点明父侧视角不是能力缩减）：`orch/subagent.py`（模块
  docstring + `SubAgentManager` + `_build_child_tools`）· `core/tools.py::clone`
  的 `exclude` 说明（删掉"防递归管理语义"这一旧语义残留）· `builtin/subagent_tool.py` ·
  `builtin/minimal_subagent.py` · `docs/extending.md` §9 · `docs/协议规范/13` §1 ·
  `.tasks/EXPERIENCE/子代理完整主代理实例原则-20260819.md`（权威记忆，§一 重写）。
- **机械守卫**（`scripts/check_terminology.py` 扩第二族判据——防复发）：
  **A 禁止**——旧语义表述（`防递归` / `环境共享` / `镜像 finalize_turn` /
  `简化版子代理` 等全局唯一含义项；`简化` / `裁剪` / `共享同一状态` / `共享同一份`
  需**子代理语境**才判）⇒ 红；**豁免**：否定式（"**不是**能力裁剪"）、纠正记录
  （CHANGELOG「更正」/ 原则文档旧表述对照表）、禁止清单（一行列 ≥2 个被禁词）
  ——那是"描述违规"，不是违规。
  **B 必须**——四个关键位置（`orch/subagent.py` / `docs/extending.md` /
  `docs/协议规范/13` / 原则文档）必须写出"另一个完整的主代理实例"，**缺即红**
  （防被改歪或删除）。
- **守卫自测**（`tests/test_terminology_guard.py`——**红/绿双向**）：裸旧语义三类
  检出；否定式/更正记录/禁止清单/准确表述四类豁免；B 类缺表述检出、补齐即绿；
  真仓库跑守卫**入口**（不重写扫描逻辑）。临时根**显式钉扎** `scratch_path`
  （不用 `mkdtemp`——本机 TEMP 不可用会兜底 cwd，触发污染守卫）。

**缓存纪元**：本批**不触碰** `system`/`tools` 字节（只改注释/文档/守卫与自测）
⇒ §〇 表内数值不变（`check_cache_epoch.py` 复算一致）。

### 八、测试/脚本落盘**统一管理器**（2026-10-13——用户要求"统一文件管理器 + 统一启动调用"）

**问题（用户观察 + 实测）**：落点正确需要**四件事同时成立**（根解析 / 钉扎 / 硬校验 /
回收），而它们此前在 `run_all_tests.py` 与 `tests/_test_bootstrap.py` **各写一份**
（`check_scratch_isolation.py` 自己记过"两处漂移曾导致'守卫以为跑了钉扎、实际没跑'
的假绿"）；更关键的是**非测试脚本完全不受保护**——开发期探针（`.tmp/scratch/probe_*.py`）
里的裸 `tempfile.mkdtemp()` 落点由 `gettempdir()` 决定，而 CPython 在 Windows 上的
候选链**末端是 `os.getcwd()`**（本机实测 `c:\temp`/`c:\tmp`/`%SYSTEMROOT%\Temp`
三者目录**存在但不可写** ⇒ 回退**必然**命中 cwd）⇒ 目录写进**仓库根**，
并让全量闸门的污染守卫把**当时并发的多个套件一起判红**（实测一次假失败）。

**方案：把 `scripts/scratch.py` 从"路径函数"升为**唯一落盘管理器**（单源）**：

- **单源 API**：`repo_root` / `room` / `scratch_dir`（既有）+ `prepare_run_room(_for)` /
  `pin` / `assert_in_room` / `current_root` / `ensure_root` / `new_dir` / `child_env` /
  `SITECUSTOMIZE_SRC` / `write_sitecustomize` / `cleanup_owned`；子树名与 env 键名
  （`SUB_TMP`/`SUB_HOME`/`SUB_CWD`/`SUB_PYSITE`、`DACH_TEST_TMP`/`DACH_TEST_HOME`/
  `DACH_REPO_ROOT`）也在此单源。
- **runner 收口**：`_SITECUSTOMIZE` 字符串与 `_write_sitecustomize`/`prepare_scratch`/
  `build_child_env`/`CHILD_CWD_NAME` 的自持实现**删除**，改为调管理器（行为逐字不变）。
- **测试面收口**：`tests/_test_bootstrap.py` 改为门面（对外签名与行为不变——
  `setup_stdout`/`scratch_path`/`temp_root`/`isolate_temp_dir`）。
- **非测试脚本入口（新）**：`scripts/scratch_run.py <script.py> [args…]`——同进程
  `runpy` 执行、先钉扎、退出回收；实测对照：直接跑 ⇒ 落**仓库根**，经它跑 ⇒ 落
  `.tmp/scratch/script_*/`。
- **越界落点收口**：`check_command_completion`（自拼 `.tmp/scratch` + 自钉）、
  `cli_interactive_check`（`.tmp/cli_interactive_check`）、`probe_multimodal`
  （`.tmp/multimodal_probe`）→ 全部改走管理器。
- **唯一保留的例外**（附理由）：`check_cache_epoch.py` 的 work_dir 是**仪器口径**的
  一部分——`system_norm` 只归一 `Date:` 行 ⇒ 系统提示词 `Workspace:` 行**进哈希**，
  改落点会**假报**"系统提示词变化"（实测 `d3878ace…`→`04cb4a58…`）并使历史基线
  失去可比性 ⇒ 保留固定绝对路径 + 注释写明。

**机械守卫（A–I）**：`check_scratch_isolation.py` 新增 **G 落点单源**（runner 与
bootstrap 必须经管理器、不得自钉）、**H 不得自造落点**（`tests/**`+`scripts/**`
不得自拼 `.tmp/<自名>`、不得自钉 `tempfile.tempdir`；例外白名单附理由）、
**I 非测试脚本入口真钉扎**（子进程跑裸 `mkdtemp` 探针 ⇒ 断言落点在 room 内）。

**缓存纪元**：不触碰 `system`/`tools` 字节（只改测试基础设施与注释）⇒ §〇 表内数值不变。

### 九、会话自动命名在 **CLI 完全失效**——根治：回合级语义接共享点（2026-10-13 用户报障）

**缺陷**（`[事实]`）：会话自动命名（通道 C `title`）**只在服务面**被显式调用
（`product/api/runtime.py`），而 **CLI 的三条回合路径**（交互 REPL / `--task` /
`--exec`）**全漏** ⇒ 该功能在 CLI **完全失效**（会话永远只有 id）。
根因是 0.23.0 批 C4 删 `--auto-title` 时，把触发点从平台 `orch/turn.py` 移除、
声明"由产品侧单源负责"——但产品侧的调用点**只加在服务面**。

**根治（不是补一处调用，而是让漏接线在结构上不可能）**：把"回合级后置语义"
接到**所有面共用的平台回合函数**上：

- 平台：`BuildConfig.after_turn`（产品注入位）+ `AgentComponents.after_turn`
  + **`orch/turn.run_turn` 回合收尾后调用一次**（异常不外溢：后置语义失败只告警，
  绝不影响回合结果）；
- 产品：`assembly.py` 注入 `auto_title.make_after_turn(model_calls)`
  ⇒ 凡经 `assemble_session` 的面（CLI 三条路径 + 服务面）**自动具备**；
- 服务面原先那处显式调用**删除**（它是"单面接线"的漂移来源）；
- `auto_title` API 改为**显式参数**（`session/session_mgr/session_id/messages_log/
  model_calls`，不再吃 duck-typed runtime）+ `make_after_turn()` 工厂。

**为什么这比"每面都记得调一次"对**：本项目反复踩"接线漂移"（多前端接线同源检查/
工具状态落盘接线/审批消费方 6 处各自实现）——接在共享点上，**新增展示面自动继承**。

**回归锁（此前缺的正是这一层）**：`tests/test_auto_title.py` 新增
`test_after_turn_wiring_covers_every_face`——① 装配确实注入（`components.after_turn`
可调用）；② 真实 `run_turn` **确实调用**它（探针断言四个具名实参）；③
`product/api/runtime.py` 内**不得再有** `maybe_schedule_title`（防回潮）。
**红证已做**：临时断掉装配注入 ⇒ 该文件 6/7 用例红（含本锁）；
恢复即 7/7 绿。真实 CLI 腿 **S5a 新增断言**：首条消息后会话必须拿到**生成名**
（实测 `会话名 = '任务与目标创建结果'`）。

**第二处缺口（同批修）——`--task`/`--exec` 单回合模式**：命名走 `daemon` 线程，
而单回合面跑完即退出 ⇒ 守护线程被杀、标题写不进库。实测对照：修复前
`name=''`（会话 `b9f86f8e5818`）→ 修复后 `name='一句话说清最终一致性'`
（会话 `2540f059439e`）。修法（**单源**）：`auto_title` 注册 `atexit` 钩子
**有界等待**在飞的命名线程（`EXIT_JOIN_TIMEOUT_S=5.0`；无在飞 ⇒ 零等待）
⇒ 凡用到本功能的面自动受益。**行为变化**：单回合模式多一次通道 C 小请求 +
最多 5s 退出等待（仅当命名在飞）。

### 十、单面接线四项（A1–A4）修复——服务面/脚本模式的功能补齐（2026-10-13 用户裁定按序实施）

> 来源：会话自动命名在 CLI 失效（§九）后的**同类审计**——四项同构：**实现齐全，
> 只在"某一面"被显式调用** ⇒ 其它面静默失效。方案与取舍见
> `.tasks/DONE/单面接线四项-修复方案-20261013.md`。

**A2+A3（同一处）回合边界刷新单源化**

- 缺口：平台在 `wait_policy="detach"` 下**不注入**后台结果（`core/loop.py` 只在
  `wait_all` 分支 `wait_all()+inject`），而**两面都设 detach** ⇒ 面必须自己取回；
  `drain_results` 此前**只有 CLI 交互 REPL** 调用（`repl.py::_drain_background_events`）
  ⇒ **服务面与 `--task`/`--exec` 的后台结果永久丢失**（既不进上下文也不落盘）；
  `capabilities.startup_sync` 也只有 `cli/main.py` 调用 ⇒ 服务面**从不对比、
  从不写快照基线、变更永不通知**。
- 修法：新增 `product/orch/turn_boundary.py::flush_turn_boundary(...)`——**机制单源**
  （drain → 注入 → **落盘 `messages_log`**；`take_notices` → 注入 → 落盘；
  `sync_snapshot`；`tick`），**返回展示行、不打印**（职责分离）；
  CLI REPL 改薄壳（行为逐字不变）、`--task`/`--exec` 新增调用、服务面在
  `_queue_user_text` 回合边界调用并把行经**既有 emit 通道**推给客户端；
  `startup_sync` 收口到 `assemble_session`（装配末尾）⇒ 凡经装配的面都具备，
  并删除 `cli/main.py` 的原调用（消除第二接线点）。
- 回归锁 `test_product_api::test_product_runtime_flushes_turn_boundary`
  （①装配即写能力快照 ②真实回合后 drain 行进 `messages_log` + 经 `emit` 推出）；
  **红证**：断掉服务面刷新 ⇒ 锁红（`后台结果未经 emit 推给客户端：[]`）。

**A1 服务面初始工作目录 = 显式授权（可见化，放行语义不变）**

- 缺口：CLI 启动走 `require_trusted`（未登记 + 非交互 ⇒ **显式拒绝**；
  `--allow-workdir` 写审计）；服务面**零门禁**（`rg` 在 `product/api/**` 零命中）
  ⇒ "谁授权了哪个目录"无迹可循。运行期切换两面都受 `/cd` 的
  `is_trusted_workspace` 保护（缺口只在初始目录）。
- 修法：`ProductRuntime.__init__` 调 `require_trusted(work_dir, interactive=False,
  allow_flag=True)`——**只取决策不拒绝**（构造参数即显式动作，等价
  `--allow-workdir`）；未登记 ⇒ 写一条与 CLI **同源**的
  `workspace-trust/allow-flag` 审计行。**拒绝档不在本轮**（需强约束的部署自行前置判定）。
- 回归锁 `test_product_api::test_service_face_records_unregistered_workdir_grant`；
  **红证**：断掉调用 ⇒ 锁红（无 `audit.log`）。

**A4 服务面回合间续跑接线**

- 缺口：驱动件只有 CLI 交互 REPL（`repl.py::_maybe_continue`）⇒ 服务面有 `/goal`
  与 goal 工具族、长驻进程却**永不续跑**（而"会话内回合间自动续跑"是 goal 的
  本意能力——`.tasks/DONE/认知修正-goal续跑与supervisor边界-20261011.md`）。
- 修法（按该定稿的落点/路径要求）：`continuation.next_turn_input(...)` ——
  **通用驱动件单源**（问入口 → 节奏等待（可中断）→ 通用注入 → 返回下一回合输入；
  **不认识任何具体来源**）；CLI REPL 改薄壳（行为不变）；服务面回合边界问来源 ⇒
  有请求则**注入一条用户消息**（与 `/goal continue` 同一注入路径）+ **入队**
  `KIND_USER_TEXT(source="continuation")` ⇒ 由队列在**下一次驱动**时起回合。
- **语义边界（不失控）**：`run()` 语义不变（不在回合内自起回合、不阻塞调用方）
  ⇒ 零意外成本；预算闸门仍在来源内（越界 ⇒ 不入队）。是否让服务面**自动消费**
  （pump / auto-drain）**留待单独裁定**。
- 回归锁 `test_product_api::test_service_face_enqueues_continuation`；
  **红证**：断掉驱动 ⇒ 锁红（`服务面未把续跑输入入队：[]`）。

**随动**：新模块入包（重建本地 wheel——版本仍 0.34.0）· 功能树重生成 ·
方案报告 `.tasks/DONE/单面接线四项-修复方案-20261013.md`（执行状态已回写）。
**缓存纪元**：只新增/移动**调用点**与注释——`system`/`tools` 字节零触碰。

### 十一、单面接线四项（A1–A4）**收尾**——补齐"未做的部分" + 防回潮守卫（2026-10-13）

> 来源：§十 实施后逐项复核（`.tasks/DOING/待办清单-20261013.md` §一）——把 A1–A4
> 各面**仍缺的行为**补齐，并加机械守卫防回潮。收尾前先过 `ROADMAP.md` §零 铁律自检
> （见本节末表）。

**A1 工作目录信任档（三处补齐）**

- **严格档 `trust_policy="enforce"`**（`ProductRuntime` 构造参数，默认 `"explicit"`）：
  未登记目录**拒绝构造**（抛 `RuntimeError`，消息带 CLI 同款修复指引）——与 CLI
  非交互档**同语义**；默认档**零行为变化**（第三方嵌入不受影响）。
- **拒绝同样落审计**（`workspace-trust` / `deny`）——可追溯"谁尝试了哪个未登记目录"。
- **运行期切换与构造期同源**（A1-c）：`rebind_work_dir` 复用**同一个**信任档函数
  ——此前 `/cd` 有 `is_trusted_workspace` 门禁而**直接调 API** 没有 ⇒ 同一能力
  （切工作目录）两条路径（**违反路径单一**）。现在：经 `/cd` 时目标已登记 ⇒
  不重复写审计；直接调 API ⇒ 补显式授权审计；`enforce` 档下**先判后改**
  （拒绝时不留半更新状态）。
- **文档**：`docs/extending.md` §13.1 写明"构造 `work_dir` = 显式授权（等价
  `--allow-workdir`）；运行期切换走 `/cd` 门禁 + API 同源审计；`enforce` 档语义"。

**A2/A3 回合边界（两处补齐）**

- **能力变更通知**加回归锁（此前只锁"后台结果行 + 快照落盘"，`take_notices`
  通知路径无锁）。
- **防回潮守卫** `scripts/check_single_source.py`（新，已挂全量回归）：
  S1 `startup_sync` **装配单源**（只允许 `assembly.py` 调用——出现第二接线点即红）；
  S2 `flush_turn_boundary` **三面覆盖**（CLI 交互 / CLI 脚本 / 服务面——缺任一面即红）；
  S3 `next_turn_input` **两面覆盖**。**红证**：S1/S2 两类判据均已实测能红。

**A4 回合间续跑——服务面真正生效（此前只入队、无人消费）**

- **缺口**：`process_until(item_id)` 在**目标条目完成即返回** ⇒ 回合边界入队的续跑
  条目留在 pending，服务面长驻进程里**没人消费** ⇒ 续跑永不发生（"注入 + 入队"
  只是半个闭环）。
- **修法**：`InputQueue.process_until(..., drain=False)`——`drain=True` 时目标条目
  完成后**继续消费到队空**（与 CLI REPL 的 `process_all()` **同语义** ⇒ 路径单一）；
  由构造档 `ProductRuntime(auto_continue=False)` 选择，**默认关**
  （`[goal].auto_continue` 默认 true ⇒ 默认开等于"部署即自燃"）。
- **端到端验证**（零成本 · FakeAdapter）：① 探针来源 ⇒ 默认档条目留在队列 /
  `auto_continue=True` ⇒ 队列被消费到队空、续跑回合的输入进 `messages_log`；
  ② **真实 goal 来源**（goal pack 的 `GoalContinuationProvider`，含"续跑即记账"）
  ⇒ 注入 + 自动起回合 + **预算闸门有界停止**。
- **节奏差异（有意，已文档化）**：CLI 有 `interval_s` 节奏等待（交互面——给用户
  反应时间 + Ctrl+C 可中断）；服务面**不等待**（程序化面在回合处理内 sleep 只会
  拖长调用方等待）。

**修中发现的真实缺陷（如实）**：`drain` 初版在 `self._lock` 内调用 `process_next`
（非可重入锁）⇒ **自锁死**（首个用例即挂起，测试超时暴露）；已改为"锁内只做完成
判定、锁外做 drain 循环"。

**随动**：`README.md`（根 + 包内）与 `ARCHITECTURE.md` 测试口径 → **145 套件 + 15
检查脚本 = 160 项**（新增守卫随动）；功能树重生成。
**缓存纪元**：只新增/移动**调用点**、构造参数与注释——`system`/`tools` 字节零触碰
（`check_cache_epoch.py` 复算：`d3878ace540d93d9…` / `1da535208aa99c49…` **逐字不变**）。

**设计语义自检**（`ROADMAP.md` §零 铁律逐条）

| 铁律 | 本批如何满足 |
|---|---|
| 底座零约定 / 不可倒置 | 信任档、续跑开关、审计落点全在 `product/*`；平台（core/llm/orch/builtin）零改动 |
| 生产级别 | 两个新行为**默认关**（`explicit` / `auto_continue=False`）⇒ 零回归；拒绝档落审计；守卫防回潮 |
| 教学标准 / 高可阅读 | `docs/extending.md` §13.1 一节写清两面差异与档位；参数与判据自解释 |
| 职责分离 | 机制（`turn_boundary` / `input_queue` / `continuation`）与策略（`ProductRuntime` 档位）分离；机制函数**不打印**，展示由面决定 |
| 路径单一 | 信任判据单源 `require_trusted`；队列消费语义单源 `process_until`；续跑驱动单源 `next_turn_input`；装配单源 `assemble_session` |
| 语义一致 | 信任档对齐 CLI 非交互档；`drain=True` 对齐 CLI `process_all`；续跑"注入即一条用户消息"与 `/goal continue` 同路 |
| 高性能 | `drain` 默认 False；`process_until` 无条目即返回；守卫是 AST 静态扫描（0.4s） |
| 缓存稳定 | `system_norm` / `tools` 复算**逐字不变**；一切新增只走 user 前缀 / 消息尾部 |

### 十二、启动优化 P1+P2（2026-10-13——实测热点驱动）

> 来源：用户报"启动慢"。实测（Windows / conda base / 源码模式 / `--exec /help`，
> 零 LLM 成本）：总启动 **15.1–17.8s**。完整取证、方案与取舍见
> `.tasks/PLAN/启动优化-热点定位与方案-20261013.md`（含探针脚本路径）。

**实测热点（优化前）**

| 阶段 | 耗时 | 占比 |
|---|---|---|
| MCP `start_server` × 2（**串行**） | 10.73s | 49.6% |
| 沙盒 docker 探测（`mode="auto"`，**无缓存**） | 5.10s | 23.6% |
| 其余（配置发现 / 装配 / argparse） | ~5.28s | 24.4% |
| import CLI 模块 | 0.39s | 1.8% |

**P1 —— MCP 批量启动：并行化 + 单源**

- 缺口：批量启动在**三处各自串行 for 循环**（`orch/bootstrap.py` 主装配 ·
  `product/orch/assembly.py` 子实例 · `product/orch/agents.py` 预设激活）——同一能力
  三处实现（违反 `ROADMAP` §零 "路径单一"），且每个 server 4.8–5.4s 相加。
- 修法：`MCPManager.start_all(servers, *, build, parallel=True)`——**单源**
  （`build` 由调用方**注入** ⇒ builtin 不依赖 orch，分层方向不变）；返回
  `[(name, ok, error)]`，**顺序与配置一致**（确定性）、单点失败**不阻断**其余。
  启动路径两处调用点收敛（`bootstrap` / `assembly`）；**预设激活路径未纳入本轮**
  （非启动热点——其 config 内联构造的收敛另议，已就地注释登记）。
- 实测（同机同配置）：串行 9.67s → 并行 5.81s（**-40%**）。

**P2 —— 沙盒 docker 探测：跨进程缓存 + 缩短超时**

- 缺口：`mode="auto"` **每次启动**都跑 `docker info`（Docker Desktop 未运行时**卡满
  timeout**）——实测 5.10s。
- 修法（**依赖倒置**——core 零约定、不读产品目录）：
  ① `core/sandbox.py`：`docker info` timeout 3s → **1s**；
  ② `create_sandbox(docker_available=…, docker_reason=…)` 与
     `DockerSandbox(…)`：非 `None` ⇒ **采用调用方结论、不探测**；`None`（默认）
     ⇒ 自行探测（平台语义逐字不变）；
  ③ `product/orch/sandbox_policy.build_sandbox`：`auto` 档先查**跨进程缓存**
     （`<work_dir>/.deeparche/sandbox_probe.json`，TTL 600s，`paths.local_path`
     单源），**只缓存"不可用"**——可用时探测 <0.5s 故不缓存 ⇒ Docker 一旦启动
     **下次启动立刻识别**（缓存不会让"可用"迟到）；显式 `mode="docker"` **绕过缓存**。
- 实测：5.07s → **0.00s**（缓存命中）。

**实测对比（优化前 → 后）**

| | 优化前 | 优化后 |
|---|---|---|
| 启动总耗时 | 15.1 – 17.8s | **8.9 – 9.8s**（3 次稳定值） |
| 其中沙盒探测 | 5.10s | 0.00s（缓存命中） |
| 其中 MCP（2 server） | 9.67s（串行） | 5.81s（并行） |

⇒ **省 ~6–8s（约 45–50%）**；首次运行（缓存未命中）仍付一次真探测（~5s，下次即免）。

**回归锁**：`test_mcp::test_start_all_parallel_and_ordered`（并行 + 顺序确定 +
单点失败不阻断）· `test_sandbox::test_docker_probe_injection_skips_subprocess`
（注入 ⇒ 零探测；`None` 保持平台默认语义）·
`test_sandbox::test_docker_probe_cache_roundtrip`（首跑探测+落盘 / 再跑零探测 /
显式 docker 绕过）。
**缓存纪元**：零触碰（`system` / `tools` 字节不变——只改调用点与探测路径；
`check_cache_epoch` 复算一致）。
**未纳入本轮**：P3（MCP **惰性连接**——会改 `tools` 字节 ⇒ 缓存纪元变化 + 语义变化，
需单独立项）· P4（文件系统路径解析 ~1.8s，待定位具体调用点）。

### 十三、热更新时机改造 + MCP 增删改热更新（2026-10-13 用户裁定）

> 来源：用户报障与裁定——① 改 `deeparche.toml` 的 MCP 配置后**必须重启进程**才能
> 用新增 server；② 热更新的**应用时机**应如何设计。既有设计核实见本节末。

**时机改造：探测实时 + 应用挂轮次边界**

- 缺口：轮询探测到签名变化后**立即** `refresh_fn(registry)` ⇒ 回合进行中换 tools
  会让"本轮 schema vs 执行"出现窗口不一致（模型已按旧 schema 生成 tool_calls）。
- 修法（用户裁定）：`HotReloadManager` 拆成**探测**与**应用**两段——轮询只把变化
  源记入 `_pending`（**不**立即 refresh）；新增 `pending()` / `apply_pending(registry=None)`，
  **应用**统一由 `turn_boundary.flush_turn_boundary` 在**回合边界**调用（该钩子
  CLI 与服务面共享 ⇒ 两面时机一致）。应用成功 ⇒ 触发视图回填回调；失败 ⇒
  **保留 pending**（下次边界重试）+ 经 `on_error` 可见。
- 顺序约束：`apply_pending` **先于**能力变更通知（`take_notices`）——apply 触发
  refresh 才会让能力面记录变更，通知才能反映"本次应用"。

**MCP 增删改热更新（两个真实缺陷）**

- 缺陷①：`_mcp_sig` 用**内存快照** `toml_config` 做签名 ⇒ 改文件**签名不变** ⇒
  热重载**根本不触发**（skills/用户工具用实时文件 stat——三者口径不一致）。
- 缺陷②：`_mcp_refresh` 只对**已存在**的 server 调 `restart(name)`，异常被
  `except: pass` 静默吞 ⇒ **新增的 server 永不生效**、**删除的残留**。
- 修法：① `_mcp_sig` 改为**实时读配置**（`load_config(work_dir)` 的 `mcp.servers`
  序列化）；② 新增 `MCPManager.sync_configs(servers, *, build, scope, parallel)`
  ——**差量同步**（配置有/运行态无 ⇒ start；运行态有/配置无 ⇒ stop；两边有但
  配置变 ⇒ restart），返回 `[(name, ok, error)]`。
- **归属（owner）账本**：`start_server(config, *, scope="global")` 记
  `_owners[name]`，`sync_configs` **只同步本 scope** ⇒ 全局配置同步不会误停
  智能体级（`agent:<name>`）连接（`agents.py` 注释登记的"切出残留 / 误断"边界
  由此闭合）；`restart` **不改归属**。

**既有设计核实（用户要求——如实汇报）**

- **skills 变更通知**：`capabilities.take_notices` 只产出**一行纯文本**
  （"技能库已更新：…" / "MCP 已更新：…"）——**没有**更完善的结构化方案；
  `[能力变更]` / `[后台任务完成]` 两个前缀由 `flush_turn_boundary` 落
  `messages_log` 时加 ⇒ 可直接作为渲染判据（下一批据此改渲染）。
- **agents 变更的会话内设计**：**成立**——`/agent` 切换后
  `context.inject_persistent(wrap_agent_prompt(...))`（user 级持久注入，不动
  system 前缀）；`prompt_mode="system"` 档只在**显式** `/agent-prompt-mode`
  切换时 `clone_with_system(stable)` 重建。**"压缩后替换 system" 未找到该机制**
  （`core/compaction.py` 无 system 重建痕迹）⇒ 按"不存在"继续。

**回归锁**：`test_hot_reload::test_poll_marks_then_boundary_applies`（旧契约
"轮询即 refresh"按新契约**改写**，非删除）· `test_hot_reload::
test_turn_boundary_applies_hot_reload`（接线防回潮）· `test_mcp::
test_sync_configs_diff_and_scope`（新增即生效 / 移除断开 / 变更重启 / scope 隔离）。
**缓存纪元**：零触碰（未改任何工具描述）。

**下一批（未做）**：智能体专有能力自动重载 · `/agent` 候选实时重扫 ·
通知渲染修正。

### 十四、`/agent` 候选实时重扫 + 通知渲染单源（2026-10-13 用户裁定）

**`/agent` 候选实时重扫（用户报障）**

- 缺陷：补全器（`agents_getter`）与 `cmd_agent` 无参菜单都取**装配期快照**
  （`env.agent_presets` / `ctx.agent_presets`）⇒ 手动新建 / 改名 / 删除
  `.deeparche/agents/<name>/agent.toml`（或改 `description`）后候选**仍是旧列表**
  （全仓唯一重扫路径是 `/agent-new` 写盘之后）⇒ `/agent <新名>` 也切不过去。
- 修法：新增 `repl._discover_presets_now(env)`——每次调用**实时重扫**（与
  `/agent-new` 同源 `discover_presets`；失败回退快照，不阻断输入）；补全器与
  `cmd_agent` 无参菜单同源改用它。**顺带修正**：补全首项此前写 `build`
  （R-1 2026-10-06 已移除的旧别名，而 `cmd_agent` 只认 `code`）⇒ 改为 `code`。

**通知渲染单源（用户裁定：不要"独特渲染"）**

- 用户裁定与理由：会话落盘到 user 会话，若用**独特渲染**会导致 resume 等渲染
  复杂度上升、不便维护、造成隐含设计 ⇒ **去除复制设计标记、只用结构化文本标记**，
  通知**作为 user**（落盘 + 渲染）。
- 取证结论（据此实施）：通知**本来就是** `role=user` 落盘 + `inject`（user 前缀）
  ⇒ 它就是一条用户消息；`_render_history` 的 `if role == "user"` 分支**已经**用
  `renderer.user_input(...)` 渲染它 ⇒ **历史渲染无需任何特殊处理**。用户看到的
  "挤在 `>` 提示符处、半像半不像"**只来自 CLI 的即时裸行打印**
  （`repl.py` 的 `print(f"{DIM}  {line}{RESET}")`）——同一内容两种样式。
- 修法（零特殊样式、零 resume 复杂度、模型仍立即可见）：提取
  `banner.render_user_message(msg, renderer)`（**单源**——历史渲染与即时通知共用），
  `_drain_background_events` 增加 `renderer` 参数并按**用户消息**样式渲染通知行
  （`renderer=None` ⇒ 回退既有 `print`——非交互/测试路径行为不变）。
- **不做**：前缀识别 / 第二套样式 / "只落盘不注入"（后者会让模型**本轮**看不到
  工具面变更，且 resume 时经 `messages_to_turns` 重建使该通知**突然出现** ⇒
  语义跳变；评估详见本轮设计讨论）。

**回归锁**：`test_cli_integration::test_agent_candidates_rescan_live`（手动新建预设
立即可见）· `test_cli_integration::test_notice_rendered_as_user_message`
（`render_user_message` 单源 + 空内容不渲染）。
**缓存纪元**：零触碰（未改工具描述与 system 前缀）。

**未做（下一批）**：智能体专有能力（当前预设 `agent.toml` 的 skills/tools/mcp）
**自动重载**——需先定"重载边界"（卸载旧 scope + 重载当前预设的时机与失败回退）。

### 十五、热重载系统**三档化**（批 A：统一底层）— 2026-10-13 用户裁定

> 完整设计与可行性判定：`.tasks/PLAN/热重载系统-完整设计-20261013.md`。用户要求
> "设计出真正完善的系统（不能妥协）；若断定不能实现则宁可不做" ⇒ **判定可做**
> （依据：`ToolRegistry.clone()` 已证明注册表可拷贝 ⇒ 原地快照是同构扩展；
> 探测/应用分离已落地；各源 refresh 本就自带失败容错）。

**三档（同一底层、同一路径、同一兜底）**

| 档位 | 配置 | 行为 |
|---|---|---|
| 关闭（**默认**） | `hot_reload = false` | **不创建管理器**（连探测线程都没有）⇒ "需重启"是真的 |
| 自动 | `= true` + `hot_reload_mode = "auto"` | 轮询探测（**去抖**）⇒ **轮次边界**应用 |
| 手动 | `= true` + `hot_reload_mode = "manual"` | **不启线程**（零后台开销）；工具/命令触发时**即时应用** |

- 白名单 `hot_reload_sources = []`（空 = 全部；取值 `skills` / `user_tools` / `mcp` /
  `agent`）——**硬边界**（显式请求白名单外的源也被跳过并带原因）；
- **非法取值 ⇒ fail-visible**（构造期抛错，不静默忽略配置）——校验**总是执行**
  （即使关闭档也校验）；
- **默认值 `true` → `false`**（用户裁定）：这是**行为变更**（此前自动热重载，此后需
  显式开启）。

**统一入口与兜底**

- `HotReloadManager.reload(names=None) -> ReloadReport`——**三档唯一应用入口**；
- **逐源快照回退**：每源 refresh 前 `registry.snapshot()`，失败 ⇒ `registry.restore(snap)`
  ⇒ **回到内存旧版本**（**磁盘文件不动**——用户明确要求）；一源失败**不影响**其余；
- 新增 `core/tools.py::ToolRegistry.snapshot()/restore()`（**原地**内容替换——对象身份
  不变 ⇒ `loop.tools` 与既有视图引用继续有效；`clone()` 返回**新实例**，无法完成原地回退）；
- `ReloadReport`（`ok` / `failed` / `skipped` / `rolled_back` + `summary()`）——统一返回
  形状，供通知与（批 C 的）工具共用；
- `apply_pending()` 改为 `reload(pending)` 薄壳（返回成功源名——既有契约不变）。

**回归锁**（`test_hot_reload`）：配置校验（默认关闭 + 非法 fail-visible）· `reload`
逐源回退（失败回内存旧版本 + 一源失败不影响其余）· manual 档不启线程 + 白名单硬边界 ·
`ToolRegistry` 原地快照/回退。

**缓存纪元**：零触碰（未改工具描述与 system 前缀）。

**未做（批 B/C/D）**：源集构造下沉共享装配（修"服务面完全没有热重载"）+ 第 4 源
`agent` · 工具 `hot_reload` + 命令 `/reload` · 文档与 .tasks 收口。

### 十六、热重载系统（批 B1 / C / D）——服务面获得热重载 + 手动触发面（2026-10-13）

> 承接 §十五（批 A：三档统一底层）。完整设计与裁定：
> `.tasks/PLAN/热重载系统-完整设计-20261013.md`；施工清单：
> `.tasks/PLAN/热重载批CD-实施清单-20261013.md`。

**批 B1 源集构造**下沉共享装配**（`d6b0da8`）**

- 缺陷：`_hot_reload_sources`（源工厂）**只在 `product/cli/main.py` 被调用** ⇒ 服务面
  （`ProductRuntime`）不传源集 ⇒ `HotReloadManager` 从不创建 ⇒ skills / 用户工具 /
  MCP 的变更在服务面**一律不生效**（长驻进程必须重启）。这是本会话第 5 例同族
  "实现齐全、只在某一面被调用"的缺陷。
- 修法：`assemble_session` 在 `hot_reload` 开启时**自建源集**（`AssemblyConfig` 新增
  `extra_dirs` 字段转交）；调用方显式提供则**优先**（零回归）。
- 锁：`test_product_api::test_service_face_has_hot_reload_when_enabled`。
- ⚠️ **定位教训（如实记录）**：首轮误判为"未生效"——实为**断言挂错对象**
  （`rt.assembly` 是 `AssemblyResult`，管理器在其 `components` 上）。⇒
  **断言失败先怀疑断言本身**，尤其跨层对象。

**批 C 手动档触发面：工具 `hot_reload`（`3fd1f72` + `6e30995`）**

- 新增 `product/tools/hot_reload_tool.py`：与 auto 档**共用同一底层**
  `HotReloadManager.reload`（**单一入口**，不新开实现）；失败信息随
  `ReloadReport.summary()` **返回给模型**（逐源原因 + 已回退标记）——满足"失败将失败
  信息告知模型"。
- **关闭档不注册**（工具面零占用）；接线走**注册表挂状态**
  （`hot_reload_tool.attach(registry, mgr)`，与 `_state.register_tool_state` 同惯例）
  ⇒ **零调用点改动**（CLI 经回调注册、服务面经 `default_tool_registrars` —— 两条路径
  都不需要知道热重载存在）。
- 锁：`test_product_api::test_hot_reload_tool_registered_only_when_enabled`
  （开启档注册 / 关闭档不注册 / **失败原因可见**）。

**批 C-3 缓存纪元：实测**无需随动**

工具只在 `hot_reload = true` 时注册 ⇒ **默认档工具面字节不变** ⇒
`check_cache_epoch.py` 复算**绿**（`system_norm` / `tools` 均未变）。
（若将来把默认值改回开启，须按该守卫输出登记新的 `tools_sha256`。）

**批 D 文档**

- `docs/extending.md` 新增热重载配置小节（四项配置 + 三档语义 + 逐源回退兜底 + 工具用法）。

**批 C-4 命令 `/reload`（与工具同源）**

- 在 `product/tools/hot_reload_tool.py` **同文件**注册（与 `persistent` 族"工具 + 命令
  同源同文件"一致）：`/reload [skills user_tools mcp agent]` ⇒ 调同一
  `HotReloadManager.reload`；**关闭档一并消失**（注册在同一 enabled 分支内）⇒
  默认档**命令数不变**（`check_doc_drift` 实测仍 32 条 ⇒ `CONTRACT.md` 无需改）。
- 未声明 `args_sources`（源名候选需另立候选源——避免"死声明"被补全守卫判红）。

**第 4 源 `agent`：当前预设文件变更自动重载（用户核心需求，2026-10-13）**

- 新增 `sources["agent"]`（`product/orch/app.py::_hot_reload_sources`）：
  **签名**扫整个预设目录树（`agent.toml` + `system.md` 的 mtime —— 不追踪"当前是谁"，
  任何预设变更都触发探测）；**refresh** 只重载**账本里的当前 scope**
  （`get_agent_state().scope` —— 与 `/agent` 切出判定同源）：重扫预设目录 +
  `activate_agent_capabilities`（**与 `/agent` 切换同一单源原语**）+ 倾向
  `inject_persistent(wrap_agent_prompt(...))`（与 `/agent` 同路 ⇒ user 注入 ⇒ 缓存安全）。
- **运行期句柄容器** `_agent_ref`（`components` / `loop` / `master_tools` / `presets`）
  由 `assemble_session` 在**装配末尾**填充——实施中实测暴露过一次
  `UnboundLocalError`（`master_tools` 在该步尚未赋值），改用**同源的 `tools`** 后通过。
- 锁：`test_product_api::test_agent_source_reloads_current_preset`（源集含 `agent` +
  当前预设变更 ⇒ 触发 `activate_agent_capabilities`）。

**真实链路验证（2026-10-13——非单测：真实装配 + 真实文件变更 + 两面共用的回合边界入口，零 LLM 成本）**

探针 `.tmp/scratch/verify_hotreload_chain.py` 实测通过：

| 环节 | 实测 |
|---|---|
| 源集 | `['agent', 'mcp', 'skills']`（**含新第 4 源**） |
| `auto` 档探测 | 轮询线程 `hot-reload` 已启动 |
| 改 `SKILL.md` | **去抖后**标记 `pending = ['skills']` |
| `flush_turn_boundary`（**回合边界**——CLI 与服务面共用） | 返回 `工具面已应用变更：skills（下一回合生效）` + `技能库已更新：~1（probe）——需要时用 skill_search / skill_list 查看` |
| 应用后 | `pending` 清空 |

⇒ **探测 → 去抖 → 标记 → 回合边界应用 → 能力变更通知** 整链在真实装配下成立
（通知行即 `take_notices` 取到 refresh 产生的变更——两段顺序约束也一并被验证）。

**剩余（如实）**：无功能缺口——三档 / 白名单 / 逐源内存回退 / 工具 / 命令 / 四类源
（skills · user_tools · mcp · agent）**全部落地**；唯一未做的是"智能体级 MCP 的 owner
隔离在真实『切预设 + 全局同步并发』场景下的实测"（单测已覆盖差量同步与 scope 隔离）。

**验证**：全量闸门 **160/160**（235.7s）· 缓存纪元零触碰 · 功能树重生成 · wheel 重建
（新模块入包）· 新增 3 条锁（服务面热重载 / 工具注册三态 / 配置校验与回退在 §十五）。

### 十七、系统通知**来源标记**（认知偏差修复）— 2026-10-14 用户指出

> 用户指出：`> MCP 已更新：−2（browser, windows-mcp）——需要时用 mcp_list / mcp_find 查看`
> 这类通知**没有任何"来自系统"的标记** ⇒ 模型无法区分"系统通知"与用户发言 ⇒ 认知偏差。

**缺陷（如实）**：工具面通知经 **user 通道**进入模型上下文（**必要**——模型必须知道
工具面变了，否则可能继续用旧工具名），但此前三段处理**不一致**：

| 环节 | 内容 | 标记 |
|---|---|---|
| **注入给模型**（`context.inject`） | 裸文本 `MCP 已更新：−2（…）——需要时用 mcp_list / mcp_find 查看` | ❌ 无 |
| 落盘 `messages_log` | `[能力变更]\n…` / `[后台任务完成]\n…` | ✓ 有（但**只在 resume 时**经 `messages_to_turns` 进上下文） |
| CLI 渲染 | `> MCP 已更新：…` | ❌ 无（`>` 还强化了"像用户说的"） |

⇒ 模型完全可能把"MCP 已更新"当成**用户的要求**去回应（去 `mcp_list` 检查、或反问用户）。
`[事实]` 上一轮（§十六"结构化"）只解决了**面与面之间**与**落盘前缀**，**漏了模型侧文本
的标记**——本轮补齐。

**修法（统一 XML 标记 + 单源）**

- 新增 `product/orch/system_notice.py`（**单源**）：`wrap(kind, text)` / `is_notice(text)`；
  标签 `<system_notice kind="…">…</system_notice>`（与既有 `<subagent_result>` 信封**同族**
  ——模型对该形态的边界识别最可靠）；`kind` 取 `skills` / `mcp` / `background` /
  `hot_reload` / `agent` / `continuation`（**能力面自持**）。
- `capabilities.take_notices` 改为返回 `[(kind, text)]`（前缀不再写死在文案里）。
- `flush_turn_boundary`：**注入 / 落盘 / 返回展示**三处**全部**经 `wrap`；并**补上**
  "热重载已应用"的**注入**（此前只返回展示行 ⇒ 模型不知道工具面已变 ⇒ 可能用旧工具名）。
- `continuation.inject_continuation`（goal 续跑，**同走 user 通道**）也统一
  `wrap("continuation", …)`（用户裁定"连续跑注入一并统一"）。
- **渲染不改样式**（用户裁定"显示标记"）：`apply` 仍为系统样式（DIM）、`notice`/`background`
  仍为用户消息框——标记作为**文本**呈现 ⇒ **无第二套样式、无 resume 复杂度**。

**真实终端复验（pty + 真实回合）**

```
  <system_notice kind="hot_reload">        ← DIM（系统样式，无 ">"）
  工具面已应用变更：skills（下一回合生效）
  </system_notice>
> <system_notice kind="skills">            ← 用户消息框 + 真实时间戳
  技能库已更新：~1（probe）——需要时用 skill_search / skill_list 查看
  </system_notice>
  [2026-10-14 15:29:00]
```

⇒ **模型与用户都能明确区分**"系统通知"与"用户发言" ⇒ 认知偏差消除。

**回归锁**：`test_product_api::test_system_notice_marker_single_source`（`wrap` 形态 +
`is_notice` + **注入/落盘/展示三处都带标记**）· `test_capabilities`（结构化返回断言）·
`test_product_api::test_product_runtime_flushes_turn_boundary`（落盘标记断言）。
**缓存纪元**：零触碰（标记只出现在**新增的 user 前缀文本**——system 前缀不动）。

## 0.34.0（2026-10-12 发布——Forgejo 自托管——统一审批 API + 全局目标 pack + 多轨计费 + 工具面自持）

> 发布源分支 `dev_approval_api` · 基点 0.33.0（`9276b7c`）· 含 **92 个提交**
> （feat 24 / fix 33 / docs 31 / test 2 / chore 1 / style 1）

**工具面纪元（必读）**

| 项 | 0.33.0 | **0.34.0** |
|---|---|---|
| 工具数 | 24 | **31** |
| `system_norm_sha256` | `c4e932604d074776…` | **`d3878ace540d93d9…`** |
| `tools_sha256` | `17679a988998775f…` | **`a8c79d82d9ae6796…`** |

- **新增 7 工具**：`goal__set` · `goal__status` · `goal__update` · `goal__pause` · `goal__resume` ·
  `goal__done`（全局目标 pack）· `goal__audit`（harness 工具审计）
- **schema 变化 4 项**：`config_info`（新增 `topic=extend` 扩展契约通道）· `subagent` ·
  `subagent_cancel` · `workspace_scaffold`
- 度量与比对：`toolshed/audits/schema_dump_full.py`（G3 仪器 v2，本版随 T5 收入版本控制）
  + `toolshed/evidence/schema_full_v2_t8b_reviewer.json`（冻结基线）；
  开放阶段口径：跨版本前缀缓存失效一次，可接受。

> `[范围说明]` 本节是 `dev_approval_api` 上 0.33.0 之后的全部变更。**与 0.33.0 节存在部分重叠**：
> 临时数据落点的**基础修复**（`scripts/scratch.py` 单源 + `run_all_tests.py` 子进程 cwd）已随
> 0.33.0 发布；而**三条机械守卫**（`check_scratch_isolation.py` / `check_temp_dir_source.py` /
> `check_lint.py`）与 `tests/_test_bootstrap.py` 的钉扎收紧属本版。两节并存保留原始记录，
> **不做事后改写**（改写会让"当时到底写了什么"不可考）。

### 一、测试/脚本临时数据落点（基础修复随 0.33.0；本版新增三条守卫）

**铁律（用户裁定 2026-10-09）**：测试/脚本的临时数据**只能**落 `<repo>/.tmp/scratch/`——
不得进源码树（`code/deeparche`）、不得进仓库根、**也不得进系统临时目录**。
"事后清理"不算解决（残留多被 `.gitignore` 覆盖 ⇒ `git status` 干净 ⇒ 静默累积无人察觉）；
必须在**写入之前**用目录位置钉死。

**根因（实测复发三次——本次定位到完整触发链）**

1. CPython 在 Windows 上的临时目录候选链**末端就是 `os.getcwd()`**；
   本机实测 `c:\temp` / `c:\tmp` / `%SYSTEMROOT%\Temp` 三者**目录存在但不可写**
   ⇒ 一旦 `TEMP` 指向的目录不可用，回退**必然**落到 cwd（不是偶发）。
2. `run_all_tests.py` 把子进程 `HOME`/`USERPROFILE`/`APPDATA` 重定向进
   `<scratch>/home` ⇒ 候选链里 `~\AppData\Local\Temp` 一档**必然失效**；
   再叠加"临时根被删"（旧 `_prune_old_runs` 会删到活跃 run）⇒ cwd 成为唯一可写落点。
3. 子进程 cwd **就是 `code/deeparche`** ⇒ 脏输出直接写进源码树。
4. **28/130 个测试文件不导入 `tests/_test_bootstrap`** ⇒ 这些进程里
   `tempfile.tempdir` 从未被钉住，落点完全听 `TEMP`（默认 = 系统盘）。

**修复（分层——缺一不可）**

- `scripts/scratch.py`：单源落点收口为 `<repo>/.tmp/scratch/`（新增 `SCRATCH_NAME` /
  `scratch_root()`）；`scratch_dir()` 根随之收进该目录。
- `scripts/run_all_tests.py`：子进程 cwd 由包目录改为 `<run>/cwd`（**最坏情况**下脏输出
  也只落在 `.tmp/scratch/` 内）；env 构造抽成单源 `build_child_env()`（与守卫共用，
  杜绝"守卫以为跑了钉扎、实际没跑"）；`sitecustomize` 置于 `PYTHONPATH` 首位 ⇒
  每个子进程在**解释器启动期**钉住 `tempfile.tempdir`（覆盖未导入引导的测试）；
  `_prune_old_runs` 只清**名字严格早于本次**的 run（绝不再删活跃临时根）。
- `tests/_test_bootstrap.py`：导入即钉扎 `.tmp/scratch/`；**去掉 `gettempdir()` 静默兜底**
  （找不到仓库根 ⇒ 可见拒绝）；新增 `_assert_pinned()` 绊线——钉住的根若不在
  `.tmp/scratch/` 之下即硬失败。130/130 个测试文件统一导入该引导（补 28 个）。
- `scripts/check_scratch_isolation.py`（**新增机械守卫**，挂进全量回归）：
  不做事后扫描，而是构造"`TEMP` 指向不存在目录"的**最坏环境**，用真实的
  `build_child_env` + 钉扎产物起子进程，**当场量出落点**——6 项：静态导入齐全、
  无 `gettempdir()` 兜底、最坏 TEMP 下仍在 `.tmp/scratch/`、临时根中途消失走兜底仍在
  `.tmp/scratch/`、直接单跑（不经 runner）仍钉住、子进程 cwd 不得是源码树。
- **顺带修复**（本轮闸门发现的既有失败）：
  `product/cli/approval_ui.py` 的 `work_dir=os.getcwd()` 改走解析单源
  `resolve_work_dir()`（原违反 `check_workdir_source` 契约）；
  `subagent_cancel(flush=true)` 恢复为**成功面**（此前被 D06 统一送入 `ToolError`，
  又被自身 `except Exception` 吞成「错误: 取消失败（…）」）——
  契约锚点 `tests/test_subagent_cancel_flush.py::test_flush_returns_residual`。
- 既有两个残留守卫（包目录白名单 / 仓库根脏输出模式）保留为**兜底**。
### 二、飞书入站表情反馈（T33）

- **飞书入站「已收到/已完成」表情反馈**（T33 2026-10-10，入站渠道 D3）：
  受理（入队）后给**原消息**加"已收到"表情，回合收口（成功与异常都）换"已完成"
  （先删旧再新增——不堆积）；标记失败只计 `stats["reaction_fail"]` + 日志，
  **绝不阻断回合**。分层复用既有出站单源：`transport.delete_json` →
  `send.add_reaction/delete_reaction`（token 自愈 + fail-visible）→
  `FeishuClient` 门面。取值可经 `create_channel(reaction_received=…, reaction_done=…)`
  或环境变量 `FEISHU_REACTION_RECEIVED/DONE` 覆盖（空串 = 关闭该段）。
  `[实测]` 真端点枚举：**合法** `DONE/OK/THUMBSUP/THINKING/SMILE/HEART/PRAISE/CLAP`；
  **非法** `EYES/ON_IT/WATCH/STRONG/NOTED/SEE/LOOK`（code 231001）——**👀（EYES）不在
  机器人表情枚举内**，故取 `THINKING → DONE`。新增 2 项测试（12/12）。
### 三、临时落点显式化（仓库根 `tmp*` 事故根治 + 静态守卫）

- **临时落点显式化**（2026-10-10 仓库根 `tmp*` 事故根治 + 二道防线）：
  `builtin/mcp.py::_StderrTail` 的 `tempfile.TemporaryFile(...)` **未给 `dir=`**，
  而 `gettempdir()` 在 Windows 上**末端是 cwd** ⇒ `TEMP` 对该进程不可用时中间文件
  落进**进程工作目录**（实测仓库根出现被锁定的 `tmpel3ejpif`）。改：显式 `dir=` +
  **绝不落 cwd**（等于 cwd 时下沉平台中性的 `.tmp/`），并支持装配方传入 `dir`。
  新增守卫 `scripts/check_temp_dir_source.py`（AST 扫 `core/llm/orch/builtin/product`）：
  凡 `tempfile` 创建调用未显式给 `dir=` 即红——首跑扫 166 文件零违规（该站点是唯一一处）。
### 四、MCP 诊断与 CLI 交互闸门对齐（R2-T32 未测项收尾）

- **R2-T32 未测项测试暴露并修掉**（2026-10-10）：
  `builtin/mcp.py` 的 MCP 启动失败诊断由「仅尾部」改为**首尾都带**——实测 npm/npx 类工具的
  真因在**首行**（`npm error code EPERM` / `path …_cacache\tmp`），只取尾部只剩误导性建议
  （「Log files were not written… / try running as root」）⇒ 诊断被引向错误方向；
  并补上此前**缺失的 D02 直接测试**（`tests/test_mcp.py::test_stderr_head_tail`）。
  `scripts/cli_interactive_check.py`（发行前手工交互闸门）对齐当前产品：spawn 加
  `--work-dir`/`--allow-workdir`（否则被「是否加入工作区」提问挡住、启动超时）；配置由
  **项目仓库级**（2026-10-03 起不再读取）改落**本地层** `<work_dir>/.deeparche/`。
### 五、统一审批 API（T3：P1 总线 / P2 跨 agent / P2.5 显式档位）

- **跨 agent / 跨会话审批（T3-P2 2026-10-10）**——T3-P1 已把"非 TTY 的 ask 上浮 +
  外部主体作答"打通，本批补的是**跨 agent 语义**（`product/orch/approval_relay.py`）：
  1. `AgentRelayPresenter`：把 ask **转交另一个 agent/会话**作答的展示方实现
     （注册进 `ApprovalRegistry` 即生效——插件/渠道可注册更高优先级实现）；
     **同源禁止在展示侧第一步生效**（同一个 agent 不得审自己的 ask ⇒ 本次不接 ⇒
     链式回退 ⇒ 全不接则安全默认 `deny`，**绝不静默放行**）。
  2. **作答可归属**：`decide_as_agent()`（程序化面）与 `/decide <id> allow|deny|remember
     --as <agent_id>`（命令面）以 `decider="agent:<id>"` 落决策；审计 `审批人` 字段
     随之由决策方身份**单源映射**——此前非 TTY 路径恒写 `user`，
     "人敲命令批的"与"另一个 agent 批的"在 audit.log 里不可辨（跨 agent 审批不可观测）。
     超时/无人接手 ⇒ `system`（与子代理侧既有约定一致）。
  3. **缺省语义不退化**：一个展示方都没注册时仍走"总线同步桥"（发布 + 等外部主体），
     **不是**注册表的"全不接 ⇒ deny"——否则 CLI 非 TTY 路径会从"等人答"降级成"立即拒绝"。
  4. 作答词表**单源**（`ANSWER_WORDS`）：命令面与程序化面共用一份，消除第二份词表。
  5. 待批读侧同样不可达自审：`pending_for_agent()` 剔除该 agent 自己发起的 ask。
  新增 `tests/test_approval_relay.py`（10 项）；`.deeparche/approvals/` 落点不变。
- **审批：默认永不超时（T3-P2 追补——用户裁定 2026-10-10）**——修正 T3-P1 引入的
  一个**与设计相悖**的默认值：非 TTY 路径曾给 `DACH_APPROVAL_TIMEOUT_S` 默认 120s
  （"无人作答即拒绝"）。既定设计是"**审批/选择默认无限等**"（`docs/渠道能力矩阵-
  20260927.md`：CLI 渠道"无限等（进程内——无超时语义）"；webui 超时只读 toml）
  ⇒ 现改为：
  1. **缺省 `timeout_s=None`（无限等）**；超时语义只存在于**显式配置**处，且走
     **同一条路**（同一 `timeout_s` 字段 → 同一 `TIMEOUT` 枚举 → 同一审计映射 `system`）：
     渠道侧 = 飞书异步渠道构造参数（默认 300s）/ webui `[webui]` toml；
     非 TTY CLI = 显式设 `DACH_APPROVAL_TIMEOUT_S=<秒>`（空/`0`/未设 = 无限等）。
  2. **子代理审批等待与停滞检测解耦**：此前 `_wait_approval` 直接绑
     `background_timeout`（停滞检测秒）⇒ 无人作答满 1 小时被降级 deny。现由
     **审批专属** `SubAgentPolicy.approval_timeout_s`（**默认 None = 永不超时**）
     控制；逃生门 = 取消/停机路径 `cancel_all_pending()`（拒绝未决、线程不空挂）。
  3. 真实 CLI 实测：不注入超时 ⇒ 上浮后**越过旧默认 120s 仍在待批**（136s 实测）、
     子进程存活；**迟到 145s 的 agent 作答仍被受理**且工具真执行。
### 六、全局目标 pack（T3-d 第一期）

- **P3 全局目标 pack（T3-d 第一期——仅手动唤醒，2026-10-10）**：会话之外还能活着的
  **目标态** + **治理硬闸门**（防"启动目标后关不掉 ⇒ 成本爆炸"）。
  - `product/orch/goal.py` 状态机：落盘 `<work_dir>/.deeparche/goal.json`（路径单源
    `paths.goal_path`）；三条**硬闸门**（轮次上限 / 成本上限 / 连续无进展）越界即
    **自动暂停**；**同一时刻仅 1 个活跃目标**；**唤醒不重置预算**（越界暂停必须显式加预算）。
  - 工具面 `product/tools/packs/goal/`（6 个）：`goal__set/status/pause/resume/done` +
    **`goal__audit`**（harness 工具审计：列能力/作用域/风险，并诚实标注"逐工具来源未记录"）。
  - 命令面 `/goal status|set|resume|pause|tick|done`：**预算与唤醒的授权只在用户这一侧**
    —— 工具面 `goal__set`/`goal__resume` **不接受预算参数**（否则模型能自行放宽/解闸，
    闸门就成了装饰）；`/goal tick` 是 P3 唯一记账入口（每轮 +1、成本按会话累计增量记），
    未来 P4 supervisor 调用**同一个** `record_round`（不新账本、不双路）。
  - `[边界]` **不做自动唤醒**（P4 需单独授权）；"连续无进展"的默认口径是
    `progressed=None`（**无法判定即不计**，不猜测）——自动判定进展（git 快照 diff /
    todo 状态）属后续小项。
  实测（真实 CLI）：`set --rounds 2` → `tick`×2 ⇒ **自动暂停（rounds）** → 暂停态 `tick`
  被拒 → `resume`（无预算）**可见拒绝** → `resume --rounds +3` 恢复且**已用不清零**。
### 七、审批身份与语义追补（T3-P2）

- **子代理 ask 的 `requester`：身份与人读标签**合并**（T3-P2 追补——用户裁定）**——
  此前是展示标签（`第 N 个 agent: 类型`），判据（`same_source_forbidden`）认不出
  ⇒ 子代理路径的同源禁止**不生效**。现 `requester = subagent:<id>（第 N 个 agent:
  类型）`：身份在前（`agent_identity()` 单源解析，取到首个分隔符为止）、标签在后
  （展示/审计照旧可见）。⇒ 子代理**不得批准自己的 ask**（实测：`/decide … --as
  <请求方自己>` 可见拒绝且不落决策文件；`--as parent-agent` 才受理）。
  合并/解析单源：`approval_api.compose_requester` + `agent_identity`
  （平台层 `orch/subagent_approval.py` 只拼前缀字面量——分层约束，不 import 产品层）。
### 八、R2-T1 缺陷批（D01–D23）

`[事实]` 0.33.0 之前登记的 R2-T1 缺陷卡逐条修复或明确判为设计边界（判定与证据见
`.tasks/PLAN/R2-缺陷校监与分级修复方案-20261009.md`）：

- **D01** 信任门禁清单标题改名（消除与"未生效"的措辞冲突，语义零变化）· **D02** MCP 启动失败附子进程
  stderr 尾部 · **D03/D08/D09** 审批展示**单源化**（panel 双打印 / 子代理无面板 / `approver` 字段不一致
  三处收敛到 `resolve_confirm_interactive`；「── 安全审批 ──」在 `product/**` 现只出现 1 次）·
  **D05** 未知子代理类型按成因区分并列出可用类型 · **D06** 结果信封失败面（denied/error/cancelled/
  timeout）迁 `ToolError` 哨兵（映射既有五码、文案零变化）+ 防二次包装 · **D07/D10/D16** 工具描述补
  作用域与语义限定（行为零变化）· **D11** `file_glob` 输出改相对路径（与 `file_grep` 同口径）·
  **D12** 空态文案中文化 · **D13** `thinking_effort` 描述补门控限定 · **D17** `/model` 含斜杠时整串优先匹配 ·
  **D19** 真因收敛 · **D20** 配置原子写对 Windows 瞬时占用加**有界重试**（含红/绿测试）·
  **D21/D22/D23** 结案（见 0.33.0 节）

### 九、配置与命令面收敛

- **配置读取锚统一到 `--work-dir`**（裁定 A：消灭 cwd / work_dir 分叉）；banner `config[...]` 行改用
  **生效 work_dir**（与"配置来源"行同锚）；配置来源行**陈述化** + 加载优先级（去掉"该层不在工作区"
  的歧义解释）。
- **审批落点与会话 `work_dir` 单源**（修"同一会话 `/pending` 看不到自己的待批"）；
  `approval_ui` 的 `work_dir` 改走 `resolve_work_dir()`（原违反 `check_workdir_source` 契约）；
  `/model` 含斜杠时整串优先匹配（消除与"模型 id 自身含 `/`"的供应商冲突）。
- **`checkpoint` 启动期 `git add` 撞索引锁 ⇒ 有界重试**（多进程同 `work_dir` 不再崩）。
- **DeepSeek 模型名更正**为 `deepseek-v4.1-flash`（`deepseek-flash` 标注为兼容别名）+ MCP `environment` 文档。

### 十、agents 能力补全与工具陈旧根治

- **agent 级能力的 `work_dir` 显式传入**（W0-1 未收口项闭环）；**切出按变更账本精确回滚**
  （同名覆盖还原）。
- **`workspace_scaffold` 落点改配置来源层** + 契约同步（**不做兼容**）；**`config_info` 新增
  `topic=extend` 扩展契约通道**——自建 agents/tools 说明书与权威**同源**。
- `docs/extending.md` 补**代码级约定与生效时机**（+机械守卫）。

### 十一、信任/授权块重构（CLI）

分层聚合 + **两档密度** + 色彩注入（用户裁定 2026-10-11）。

### 十二、多轨规模档计费

按**上下文长度分档**的多轨计价；**统一求值入口**（`RateContext`）；**逐 step 算钱**
（不再只在会话末汇总）。真实端到端 + CLI 交互验证见 `.tasks/DOING/`。

### 十三、全局目标续跑（会话内回合间）

- **回合间自动续跑**：通用注入入口 + `goal` 来源自持；**续跑即记账**（预算闭环）。
- **重启保护**与**结项降级**；`/goal lock` 锁定机制（锁定后模型不得修改/变更/关闭目标，
  暂停与推进不受限）+ `goal__update`。
- **默认值走声明配置**（`[goal]` 节）+ 模型可传**只能收紧**的预算（裁定 C）。
- `/goal` 改为 **goal pack 自持**（能力命令随能力面——纠正首版放错注册点）。
- `[边界]` **不做会话外自启**（supervisor 已按用户裁定撤销；`P4` 不实现）。

### 十四、工程闸门

- **ruff 最小集纳管**（`ruff==0.17.0` 进 `dependency-groups.dev`；只启 `F811`/`F821`/`F841`
  三类语言级真问题，默认全量实测 1991 项噪声淹信号故不启用）+ 清存量 6 处；
  新增守卫 `scripts/check_lint.py`。
- 新增守卫 `scripts/check_scratch_isolation.py`（构造最坏 `TEMP` 环境**当场量落点**，6 项判据）。
- 新增守卫 `scripts/check_temp_dir_source.py`（AST 扫 `tempfile` 创建调用未显式给 `dir=` 即红；
  首跑扫 166 文件零违规）。

### 十五、自维护资产区 `toolshed/`（非发行物）

`[事实]` 新增仓库根目录 `toolshed/`——把 `.tmp/`（gitignored）中**可复用/不可再生**的开发资产
复制入库（46 个：审计仪器、只读探针、发行验收脚本、W0–W3 报告、**G3 仪器与冻结 schema 基线**），
附 `MANIFEST.tsv` 台账（`source/target/sha256/class/date/note`）供日后清理 `.tmp` 时逐条校验。

- **不入发行包**：位于 `code/deeparche/**` 之外（实测 54 个 wheel + sdist 均零命中）。
- **与产品运行无关**：`toolshed/**` 不被 `code/**` 引用，不改变任何运行时行为。
- 动机见用户口径：*"deeparche harness 产品可能存在很多的问题，这也是我们提取整理非 git 文件到 git
  的原因，避免损坏项目导致不可挽回"*。
- 详细说明（含耦合度分类、已知限制、陈旧脚本登记）见 `toolshed/README.md` 与
  `.tasks/DONE/R2-T5-非git资产收束-20261011.md`。

## 0.33.0（2026-10-06 发布——Forgejo 自托管——子代理可观测/协作 + 注册契约统一 + 能力补全）

**缓存纪元：一次**——工具面 **22 → 24**（新增 `config_info`「配置说明书」、`subagent_steer`「转向/插话」；
`subagent` 加 `depends_on`、`subagent_status` 加 `structured`、`subagent_cancel` 加 `flush`）
⇒ **老会话的前缀缓存会一次性失效**（下一轮重建；之后稳定）。会话内前缀仍保证零触碰。

**破坏性变更（需改配置/工具代码）**

1. 配置驱动工具包（产品 packs 与用户 `[tools] paths`）的注册函数签名统一为
   `register(registry, *, work_dir)`——`work_dir` 为装配期工作目录（与内置工具族同源同义）。
   既有用户工具需同步改签名（本版**不提供**旧签名兼容层）。
2. `[tools] product_packs=false` ⇒ 配置说明书 `config_info` **一并消失**（此前它在总闸之外）。
3. **默认智能体名 `build` → `code`**（内置智能体重建，方案 A）：移除 `build` 旧别名（12 处）；
   旧落盘值回落默认并**可见告警**；`/agent` 与子代理清单随之更新。

**新增**

- **内置三智能体 `ask` / `code` / `plan`**——`ask` 为只读问答（`mode=primary`，写/执行黑名单同 `plan`）。
- `config_info`：配置说明书查询（只读）——按节名/关键词返回说明、**可直接粘贴的片段**、
  示例资产路径与生效配置层路径。
- `subagent_steer`：对运行中的子代理**中途纠偏/插话**（下一轮生效；已结束 ⇒ 可见失败）。
- 子代理能力补全：预设目录／内联 `[agents.*]`／子代理路径**三处字段同构**（补齐 system 倾向提示词、
  `tool_deny`、智能体级 tools/skills/mcp、`summary_prompt`、`sampling`、`[prompts]` 覆盖）。
- `[prompts]` **全 10 键可智能体级覆盖**（作用域＝该智能体自身调用，不外溢父会话）。
- **子代理＝完整主代理**：子实例获得**工作区指令注入**与逐轮**文件变更提醒**。
- 产品级共享子包 `product/assets/`（示例资产索引；`/config init`、`config_info`、守卫共用一份目录）。
- `tests/ownership.toml`（测试归属声明）+ 三条机械守卫（完备性 / 归档不残留 / 存活必有测）。
- 透明化试点：审批**决定**除 audit.log 文本行外，**结构化双写** WAL `meta`（复用既有开放插槽，不改记录格式）。

**新增（工程守卫）**

- `scripts/check_python_syntax.py`：**解释器契约 + 全量语法闸门**（挂进全量回归）。
  机械固化三件事：① 运行闸门的解释器须落在 `requires-python` 内；
  ② 语法以 `.python-version` 钉住的基准解释器为准（在更新的解释器上运行默认**失败**，
  可用 `DACH_ALLOW_NEWER_PY=1` 显式降级为可见告警）；③ 包内**每个** `.py` 必须可解析
  （此前语法错误只在某文件被当测试执行时才暴露）。
  `[边界]` `ast.parse(feature_version=...)` **拦不住** PEP 701 一类放宽（f-string 内反斜杠），
  只能靠"在基准解释器上真编译"——已在脚本 docstring 标注。
- `scripts/scratch.py`：**脚本/测试临时输出单源落点** = `<repo>/.tmp/<name>`。
  不再依赖 `tempfile.gettempdir()`（其在 Windows 的候选链**末端是 `os.getcwd()`**，
  会回退到 cwd 并污染仓库/包目录）。`run_all_tests.py`、`gen_feature_tree.py`、
  `eval_basic.py`、`stress_session.py`、`benchmark.py` 全部改用。
- 闸门新增**两个机械守卫**（任一触发即 rc=1）：包目录顶层**白名单**校验、
  仓库根**脏输出模式**校验（`dach_test_*`/`gen_tree_*`/`eval_*`/`stress_*`/`bench_*`/`tmp*`）。

**清理（兼容壳收敛，开放阶段 R1 口径）**

- 全仓兼容壳清理 4 批：A 组改述/精简、B 组删半句、C 组硬置属性与死门控、D/E 组死链与旧私有名别名；
  旧会话格式兼容收口（旧单文件读改**可见拒绝**）；删 `.legacy.bak` 备份块与死链测试。

**修复**

1. `/config init` 此前**从 CLI 不可达**（rc=0 静默 no-op）⇒ 现真能产出（并加"断言产物"用例）。
2. `orch/model_config.load_toml` 的**无解析器分支**此前静默返回空 dict ⇒ 现可见告警（含路径/原因/修法）。
3. 沙箱子进程环境白名单补 `SYSTEMDRIVE`（Windows 系统盘语义曾丢失——Windows 下 `os.environ` 键被
   CPython 统一大写，白名单过滤大小写敏感 ⇒ 需大写形态）。
4. 全量闸门运行器**不再弹控制台窗口**（此前一次全量会闪上百个窗口，实测导致系统无法交互）。

5. **`test_subagent_depends_on.py` 在 CPython 3.11 下语法错误**（该测试**从未生效**）：
   其 f-string **替换字段内含反斜杠**——自 3.12（PEP 701）才合法，而本仓
   `requires-python = ">=3.10"`。现改为**先取值再入 f-string**；并加上述解释器契约闸门防回潮。
6. **快照 `_stage_all` 的回退分批**：此前按固定 200 条，长路径下 argv 达 38,007 字符
   ⇒ 超出 Windows 命令行上限 32,767（`subprocess` 抛 WinError 206），且错误信息用回退的
   异常**掩盖了主路径真因**。现**按字节预算分批**，并在失败信息里**同时**给出
   `--pathspec-from-file` 主路径的原因（纪律：失败可见、语义一致）。
   同一用例本身也修正：其相对路径（90+90 字符）叠加临时根后**超过 Windows MAX_PATH**，
   使成败取决于"临时根够不够短"；现改为 40+40 字符 × 600 文件（保留"argv 必须超限"的意图）。
7. **两处测试在函数内 `import pytest`**（未声明依赖、且违背本仓"脚本风格、不引入 pytest"约定）
   ⇒ 恒红。现改为单源 `assert_raises` 上下文管理器（`tests/_test_bootstrap.py`）。
8. **测试/脚本临时输出落进包目录与仓库根**（实测 `code/deeparche` 361 个残留 + 仓库根 13 个，
   约 13 MB）：根因是 `tempfile` 的候选链末端为 `os.getcwd()`，而测试夹具为隔离用户配置
   重定向了 `USERPROFILE`（使 `~\AppData\Local\Temp` 一档失效）却未固定 `TEMP`/`TMP`，
   运行器又把子进程 cwd 设为包目录；残留内容被 `.gitignore` 逐条覆盖 ⇒ `git status` 永远干净、
   静默累积（并连带让归属守卫报 93 处、dist 清单守卫报 937 处"源码遗漏"）。
   现统一落 `<repo>/.tmp/`，并加两个机械守卫（见上）。

**文档**

- 配置层级校准：**两级**（用户级 + 本地级）——项目**仓库级**已于 2026-10-03 移除（含 8 条同族清理）。
- **示例资产位置变更**：`deeparche.example.toml` / `permissions.example.toml` / `agent.example.toml`
  已统一收进**包内** `examples/config/`（开发示例 → `examples/dev/`）；**文件名不变**，按路径引用的旧文档需更新。
- **开放阶段声明（R1）**：本版**不做上个版本的兼容（含上下文）**——旧前缀缓存失效一次可接受；
  会话内前缀仍保证零触碰；新版内新开上下文缓存稳定。
- 新增 `docs/决策记录/15_风险清单处置与接受边界-20261006.md`。

**迁移注意**

- 用户工具包：把 `def register(registry):` 改成 `def register(registry, *, work_dir):`。
- 若依赖 `config_info` 在 `product_packs=false` 时仍可用 ⇒ 需把总闸打开。
- 若配置里写死 `provider = "build"` 或使用 `/agent build` ⇒ 改用 `code`。

**闸门**：全量 **139/139**；归属守卫双绿（多构建 dist 清单）；G2 工具面逐项与声明一致；
CLI 真实交互闸门（源码启动 · 项目级配置来源唯一 · 缓存命中实测 · 子代理 17 场景 ·
工具面 18 项 · 小项目自主完成并经独立审计）。

## 0.32.3（2026-10-03 发布——Forgejo 自托管——补全链路根治 + reviewer 策略）

**缓存纪元：无**。相对 0.32.2：`system_norm` 与**工具面逐项一致**（改的是补全器的
dispatch、reviewer 的输入与默认提示词、以及一处输出文案，不触碰 system/tools 字节）
——升级后 prompt cache **不失效**。

**修复（全部来自用户实测）**：

1. **命令参数补全改为「注册表驱动」**（`/approval` 输空格**没有候选**）。
   根因：命令 → 候选源 有两套定义——注册表里 `CommandDef.args_source` 声明了一份，
   CLI 补全器另有一串硬编码 `elif text.startswith("/xxx ")` 分支、**从不读注册表**。
   于是 `feat(cli)` 批次给 `/approval` `/font` `/sandbox` `/workspace` `/config`
   声明的 `args_source` **没有任何消费者**（声明是死的）；而 `/revert` 一族的候选
   只活在那串分支里（注册表侧 `args_source=none`）。
   现收敛为：**注册表声明源 + `command_args` 给候选 + 调用方注入数据**——
   补全器只做"读 `args_source` → 取源 → 转 Completion"。同时补齐声明
   （`/revert`→`checkpoints`、`/revert-undo`→`revert_undo`、
   `/agent-prompt-mode`→`prompt_modes`、`/subagent-cancel`→`subagent_tasks`），
   并把 `/display` 词表与校验收敛到 `cli/display_state.DISPLAY_MODES` 一个常量。
   回归守卫：**注册表里凡声明 `args_source` 的命令，输空格必有候选**（新用例）。
2. **reviewer 默认策略 + 风险输入**（reviewer 模式下**只读访问也被拒**）。
   根因有二：① 决策点拿不到工具定义（loop 只传 name+resources）⇒ reviewer 无从
   判断"只读还是破坏性"，只能按本能保守拒绝；② **默认提示词没有任何策略**（只说
   "判断是否放行"）。现：装配期经晚绑定 getter 注入工具定义，决策时把**工具自己
   声明的风险行**（`low | 只读` 等，与审批弹窗同一份格式化——新增
   `product/orch/tool_risk.py` 单源）交给模型；默认提示词写明策略：
   **低危只读 → allow**（含工作区外只读）、**有副作用 → ask（交用户决策）**、
   **deny 仅限明确破坏性且不可逆**、不确定 → ask。
3. **`/approval` 输出文案**：原写"写入**本地级** `.deeparche/`"——配置来源统一后
   已不准确（实测落在用户级），改为"写入**配置来源层**（上面两条路径即工作区）"。

**闸门**：全量 **124/124**；约束测试（config_layers / config_authority /
cli_config_workspace / approval_persist / approval_reviewer / approval_reviewer_inherit /
permission / external_access / subagent / tool_error_codes / font_prefs）逐个绿；
**真实装配实证**（R6 用例走完整 `assemble_session` → `loop._check_safety`：只读越界
访问进入 reviewer、其输入含 `风险: low | 只读`、判决 allow）；缓存：工具面逐项零变化。

## 0.32.2（2026-10-03 发布——Forgejo 自托管——配置来源统一：读写的"来源"收敛为一套）

**缓存纪元：无**。相对 0.32.1：`system_norm` 与**工具面逐项一致**（本次只改配置的
来源解析、读写落点与展示，不触碰 system/tools 字节）——升级后 prompt cache **不失效**。

**根因（0.32.0/0.32.1 未能根治的那个）**：配置的"来源"在系统里有**四套各自演进的定义**
（① 读哪些文件 ② 写到哪里 ③ 优先级规则 ④ 各测试期望）⇒ 读写不是同一模型的两个消费者
⇒ **闭环自破坏**：读命中用户全局级（65KB、4 个 `[providers.*]`）→ 命令的写却硬编码到
更低优先层、在**项目里新建小文件** → 下次读的首个变成它 ⇒ 遮蔽用户全局级 ⇒ 用户实测
"误报未配置任何供应商" / "`/approval` 向项目 `.deeparche/` 新建 `permissions.toml`"。

**变更（用户裁决逐条落地）**：

1. **两级来源 · 来源唯一**：候选只有**项目本地级** `./.deeparche/` → **用户全局级**
   `~/.deeparche/`，**首个"有配置"的层即工作区**；命中后**读与写都只指向它**
   （禁止"从本地级读、往用户级写"这类跨层行为）。判据 = 该层存在**任一**配置文件
   （`deeparche.toml` ∨ `permissions.toml` ∨ `.env`）——只认 toml 会漏掉"只配权限 /
   只配凭证"的合法用法（那会让权限判据整片退化为默认放行）。
2. **不合并、不覆盖**：`load_config` 只读来源层的那**一个** `deeparche.toml`
   （0.32.1 的"按节选层"是过渡补丁——它消除了遮蔽的**副作用**，但读写仍不同源，
   副作用仍在生成；本版用**写同源**消除副作用的来源）。
3. **移除"项目仓库级"**（`./deeparche.toml` + `./.env`）：它与 `.gitignore` 自相矛盾
   （该文件本就被忽略，宣称的"随仓库走"在配置层不成立）、位于最高优先级且最易被顺手
   创建（闭环入口）、与 `./.deeparche/` 仅差一级目录（用户与实现都易混）。
   存量文件**不删除**；启动打印"已移除，请迁移到 …"提示。
4. **写目标统一**：`deeparche.toml` / `permissions.toml` / `.env` 的读写目标全部由
   **来源层工作区**派生（无来源时创建点为**用户级**，输出回显）。
5. **可见性（fail-visible）**：启动打印**来源层与路径**、**未生效层**（另一层也有配置
   却不在工作区）与**已移除存量**；banner 只显示生效层。
6. **`.env` 精确 > 模糊**：来源层 `.env` 是**精确指定**——其中已配的键**优先于**系统
   环境变量；未覆盖的键才回落系统环境（旧语义"三层叠加 + 系统环境永远最高"废止）。
7. **`/config init`**：从**包内示例模板**生成缺失的配置（工具与示例合一，不维护两份）；
   **已存在一律不覆盖**；`--target local|user` 指定层，缺省 = 来源层工作区。
8. **`/approval reviewer` 的 provider 继承修复**：此前 `make_checker` 构造 reviewer 时
   漏传继承源 ⇒ 配了 reviewer 模式又没写 `provider` 时**装配期直接 SpecError**
   （而预检却通过并落盘 ⇒ "落盘成功却不可用"）。现按**当前会话供应商**继承，
   装配期与运行期**同一规则**；配置非法仍 fail-visible。
9. **顺带修掉同类缺陷**：`/font` 与 WebUI 展示偏好此前把读写目标硬编码为项目本地级
   ⇒ 来源=用户级时会往**项目里新建配置**（与 `/approval` 同一种形状）。

**契约变更（升级注意）**：

- 若你在**项目根**放有 `./deeparche.toml` 或 `./.env`：本版起**不再被读取**
  （启动会打印迁移提示，文件保留）。请把内容并入 `./.deeparche/` 或 `~/.deeparche/`。
- **两级中只有一个生效**：若 `./.deeparche/` 与 `~/.deeparche/` **同时**有配置，
  只有本地级生效（启动打印"未生效：用户级 …"）。请只在一处保留配置。
- 来源层 `.env` 现在**覆盖**同名系统环境变量（`--auth` 写入的键尤其注意）。
- `deeparche --auth --auth-target project` **已移除**（未知目标可见拒绝）——
  改用 `local`（默认）或 `user`。

**闸门**：全量 **124/124**；十项约束测试逐个绿；**真实交互序列实证**（干净项目目录里
跑 15 条真实命令：项目目录**零配置文件**、配置只落来源层、写后读回一致、运行期数据
仍锚定 `<work_dir>/.deeparche/`）；缓存：工具面逐项零变化。

**⚠️ 安装注意（多构建时代——0.32.1 起，本版沿用）**：`deeparche`（产品档）与
`deeparche-platform`（底座档）是**两个包**。Forgejo 索引**只托管本项目的包、不含第三方依赖**
（openai/pillow/… 由环境已有满足）⇒ `--index-url <Forgejo>` 必须配 `--no-deps`；
而 `--no-deps` **不会**自动装 `deeparche-platform` ⇒ **两个包必须同时显式列出**：

```bash
pip install --force-reinstall --no-deps \
  --index-url https://<host>/api/packages/forgejoadmin/pypi/simple \
  deeparche==<version> deeparche-platform==<version>
```

**只装 `deeparche` 会留下"命名空间包"**（`deeparche.orch` 缺失、`__version__` 消失、
`ModuleNotFoundError`）。

## 0.32.1（2026-10-03 发布——Forgejo 自托管——配置加载修正 + 悬空引用修复）

**缓存纪元：无**。相对 0.32.0：`system_norm` 与**工具面逐项一致**（本次只改配置读取路径
与一个冻结面函数的接线，不触碰 system/tools 字节）——升级后 prompt cache **不失效**。

**修复**：

1. **配置读取改为「按节选层」**（修 0.32.0 引入的实测缺陷）：0.32.0 的"文件级命中即停"
   会让工作区一个 **39 字节**的系统自建文件（`./.deeparche/deeparche.toml` 只含
   `[model_calls.reviewer]`）**整体遮蔽用户级配置**——用户实测：在项目目录启动
   `deeparche` 时误报"未配置任何供应商"并进入首次引导，尽管
   `~/.deeparche/deeparche.toml`（65KB、4 个 `[providers.*]`）完好。
   现语义：优先级 本地 > 仓库 > 用户，逐层扫描，**某节首次出现即整节采用**（节点整取、
   不混键），更低层不再贡献该节 ⇒ `[providers]` 与 `[model_calls.reviewer]` 可**各居一层、
   各自生效**（既满足"不做键级合并"的裁决，又消除遮蔽）。
2. **`list_tree` 悬空引用**：它引用 0.32.0 已删除的 `_load_ignore_patterns` / `_is_ignored`
   （只被归档的 webui 调用 ⇒ 无测试覆盖）；现改接 `ignore_rules` 单源（与 grep/glob 一致）。
3. **新增启动诊断**：打印**各层提供了哪些配置节**（`describe_config_sources`）——
   多层并存时"我配了为何没生效"一眼可见（fail-visible，不静默）。

**升级注意**：若你在项目目录下曾由系统写操作生成过 `./.deeparche/deeparche.toml`
（通常只有一两行），0.32.0 会让它遮蔽全局配置；0.32.1 起不再遮蔽（按节生效）——
**无需改动你的配置文件**。

**闸门**：全量 **122/122**；**真实 CLI 实证**（在项目目录启动 + 真实回合对话：
模型/端点/工具面均取自用户全局配置，回复正常、退出码 0）；缓存：工具面逐项零变化。

**⚠️ 安装注意（多构建时代——0.32.1 实测修正）**：`deeparche`（产品档）与
`deeparche-platform`（底座档）是**两个包**。Forgejo 索引**只托管本项目的包、不含第三方依赖**
（openai/pillow/… 由环境已有满足）⇒ `--index-url <Forgejo>` 必须配 `--no-deps`；
而 `--no-deps` **不会**自动装 `deeparche-platform` ⇒ **两个包必须同时显式列出**：

```bash
pip install --force-reinstall --no-deps \
  --index-url https://<host>/api/packages/forgejoadmin/pypi/simple \
  deeparche==<version> deeparche-platform==<version>
```

**只装 `deeparche` 会留下"命名空间包"**（`deeparche.orch` 缺失、`__version__` 消失、
运行报 `ModuleNotFoundError`）——0.32.1 实测踩过（本机 base 环境曾处于该状态）。

## 0.32.0（2026-10-03 发布——Forgejo 自托管——文件工具保真与能力增强 + 配置严格选层）

**缓存纪元：有（一次）**。相对 0.31.0：`system_norm` **逐字节一致**（`c4e932604d074776`）；
**工具面 14 项中变更 5 个**——`file_read` / `file_write` / `file_edit` / `file_grep` / `file_glob`
（`af694071f45f3f66` → `247ccfbd64fd9b02`；工具数不变）。原因：新增参数 + 描述重写。
⇒ **升级后已有会话的 prompt cache 失效一次**（前缀变更的必然代价，无法避免）。

**本版同时包含 0.31.0 开发期工作**（该版本号曾 bump 但**未单独发行**、无 CHANGELOG 节）：
命令面补全（30 命令 · `/pwd` `/cd` `/workspace use|rename|tree` `/sessions copy`
`/sandbox` `/cancel` · **启动信任门禁** `--allow-workdir` + 拒绝退出码 3）、工作区信任清单
统一（`deeparche.toml [workspace]` 键控声明 · id/`roots` 键废除 · 零机写状态字段）、
模型变体（`inherits` / `name` / `aliases`）+ 写缓存价 `cache_write_price` + `[[cost.match]]` 定价匹配。

**升级注意（0.31.0 → 0.32.0）——4 条行为变更**：

1. **配置改为「严格选层」**（不再跨层合并）：三层（本地 > 仓库 > 用户）按优先级取
   **第一个存在**的文件、只读它——低层键不再"补进来"。**写入与读取同源**（`config_write_target`：
   选中层存在即写它；**都不存在 ⇒ 写用户级**并在输出回显）。
   ⇒ 若你此前习惯"仓库级与用户级各写一半"由合并生效，请把完整配置放到**同一层**。
2. **`file_read` 默认带行号**（`%6d\t` 前缀；`line_numbers=false` 关闭）——行号仅供定位，
   **不要**写进 `file_edit` 的 `old_string`。
3. **`file_grep` 大小写默认敏感**（对齐 rg；智能匹配需显式 `case="smart"`）；命中行格式升级为
   `文件:行:列:内容`；结果末尾新增**状态行**（`[搜索 大小写=…｜过滤=…｜上限=…｜命中=…]`）
   回显本次**实际生效**的搜索状态（避免把"没搜到"读成"不存在"）。
4. **搜索默认跳过隐藏文件/目录**（对齐 rg）并默认遵守 ignore 文件；两处**显式**放开：
   `no_ignore=true`，或用户显式 `skip_files_mode="replace"`（接管过滤列表）。

**新增能力**：

- **读写保真（根本修复）**：非 UTF-8 文件不再被"替换字符化"后写回（**不可保真 ⇒ 可见拒绝**）；
  编码/换行/BOM 按原样保持——旧实现在 Windows 上编辑 LF 文件会**整文件转 CRLF**、GBK 文件
  编辑一次即**永久损坏**；二进制文件三路径（读/写/编辑）拒绝且原文零改动；原子写升级
  （`mkstemp` 独占名 + `fsync` + 失败清理）；`[tools] text_encodings` 显式声明非 UTF-8 编码。
- **搜索能力**：上下文行（`before`/`after`/`context`）、多行匹配（`multiline`）、字面量（`literal`）、
  排除（`exclude`）、**稳定排序**、`files_only` / `count_only`（大仓库省 token）、`no_ignore`
  显式绕过、ignore 语义补齐（`**` / 前导锚定 / 目录语义 / 否定 / 字符类）。
- **编辑体验**：未命中回"最相近行 + 相似度"（**仅提示，绝不自动改动**）；成功后回**变更行摘要**；
  多匹配回现行号。
- **目录环防护**：junction / 符号链接成环不再导致遍历死循环（实测踩过）。

**变更纪律**：新增参数一律「不传即旧行为」；上述 4 条行为变更已在此明示。

**契约变更**：`test_config_layers` 的"三层合并"用例改写为"严格选层（**低层键不得渗入**）"；
`test_dach_env_overrides` 断言更新；`test_approval_persist` P3 改用 `config_write_target` 取路径。

**闸门**：全量 **122/122**；专项（保真 9 · 能力增强 17 · ignore 7 · config_layers 12 ·
approval_persist 6 · font_prefs 7 …）全绿；**每批缓存对照**（逐批可精确说明"哪几个工具变、
其余逐项不变"；其中隐藏文件/环防护批与配置批为**工具面零变化 ⇒ 无纪元**）；feature_tree
三份重生成；双 wheel 构建。**未验证**：目录环防护的自动化用例在本机因无权限创建符号链接被跳过
（逻辑已实现，Linux/macOS 上会真实执行）。

## 0.30.0（2026-09-30 发布——Forgejo 自托管——接线与真源战役：WebUI 假 UI 清零 + 配置真实来源 + 分层）

**缓存纪元：无**。相对 0.29.1：改动集中在**产品层**（WebUI 展示面 + 命令/状态投影 +
本地级配置写入），**工具面与系统提示词逐字节一致**——升级后 prompt cache 不失效。

**升级注意（0.29.1 → 0.30.0）**：

- **审批三模式在 WebUI 有独立面板**（dock「审批」）：显示**当前生效模式 + 来源
  （配置文件/会话覆盖）+ 是否已落盘 + 两个配置文件路径**。切换即**写入本地级配置**
  （`<work_dir>/.deeparche/permissions.toml` 的 `[approval] enabled`、
  `<work_dir>/.deeparche/deeparche.toml` 的 `[model_calls.reviewer] enabled`），
  写完**回读校验**并立刻生效（重启/新会话仍生效）。
  ⚠️ 切到 `reviewer` **前会预校验** provider 配置：不通过则**拒绝写入**并说明原因
  （避免写坏配置导致下次装配失败）——这是**故意的保护**，不是缺陷。
- **设置面板 + `/font` 命令**：界面字体与会话字体**分开**（`small|normal|large`），
  写入本地级 `[webui] font_ui / font_session`；`normal` = 原外观（升级不改变默认）。
- **跨区 `/resume` 的 work_dir 语义对齐**：切到别的工作区的会话后，
  `state.workspace` / Changes 面板 / `/revert` 基准 / 侧栏 `contains_current`
  **全部跟随目标目录**（此前仍指向启动目录 → 产出"看不见"）。
  边界：tools/沙箱/配置装配仍是启动期产物（有意不重建）。
- **假 UI 清零**：上下文环 → `/compact`；顶栏待决徽章可点（跳待决卡片）；
  智能体芯片显示**真实智能体名**（`checkpoint.agent`）并可点击切换（`/agent`）。
- **侧栏**：「＋添加工作区」（登记既有目录）· 会话行内更名（✎）· `/name <前缀> <名称>`
  · 投影缓存陈旧修复（语义正确优先于微缓存）。
- **展示修复**：窄屏标题栏改 JS 折叠（修 `<details>` 在 Chrome 下语言按钮消失）·
  紧凑密度真正生效（列宽/间距/圆角收紧）· 回合尾栏动作（`/revert`・`/fork`・复制）。
- **WebUI 分层重构（内部结构，无行为变化）**：`static/core.js`（原语）+
  `static/panes/*.js`（成本/Files/Changes/Plan/审批/设置六块）+ `app.js`（装配）
  ——`app.js` 4614 → 4189 行；接线守卫扩为**递归静态扫描 + "引用即可服务" +
  `app.js` 体量棘轮**（机械化防再膨胀）。

## 0.29.1（2026-09-29 发布——Forgejo 自托管——W-UI9 战役：WebUI 完善度）

**缓存纪元：无**。相对 0.29.0：**工具面与系统提示词逐字节一致**（展示层 + 只读投影面）；
升级后 prompt cache **不失效**。

**升级注意（0.29.0 → 0.29.1）**：

- **结果层（W-UI9）**：dock 新增 **Changes**（会话以来变更列表 + 状态徽章 + 单文件 diff；
  内部文件默认折叠）；**回合收口**新增「本轮产出 · N 次工具 · M 个文件 · 查看变更」。
  新 API：`GET /api/changes` · `GET /api/diff?file=`——是 `/diff` 命令的**结构化投影**
  （同一 `SnapshotRepo`、同一 baseline、同一 `diff_stat`/`diff_text`；一条 L0 实现两个信封）。
- **工作层（W-UI10）**：dock **Files**（只读目录树：进入/上一级/大小；与 file 工具**同 ignore
  语义**，展示层**强制工作区包含**——越界 400）与 **Plan**（todo 工具状态投影）**拆壳接真数据**
  （0.29.0 的 mock 占位壳已移除）。新 API：`GET /api/fs/tree` · `GET /api/plan`。
- **状态完备（B3）**：dock 成本 `pending→ready`（不再空白面板）· 线程 boot 显式「正在加载会话…」
  · 历史拉取失败**可见且可点重试**（此前 `ok:false` 会永久停在加载态）。
- **工作区交互（B1-a）**：组头 **✎ 更名**（`PATCH title`）· **✕ 移除**（`DELETE`，两段确认 +
  armed 可见文案）——**零新 API**（工作区端点前端恰 3 处调用点，契约测试断言该计数）。
- **接线守卫（A7 固化）**：新增挂回归的 `check_webui_wiring`——前端 `/api/*` 请求面 →
  服务面路由（含带查询串端点）+ 前端命令字面量 → 命令注册表单源；**单向**（服务面冗余面不报）。
- **快照面修复**：`git add` 的 argv 在文件多时超 Windows 命令行上限（实测 568 条 = 34,435 字节
  > 32,767）→ `WinError 206` 被吞 → **基线是空提交** → `/diff` 与 Changes 把**全部文件**当"新增"
  （实测 568 条噪音）。修法：pathspec 走 stdin（`--pathspec-from-file=-`）+ 分批回退 + **失败即抛**。
  修后实测 568 条噪音 → 1 条真变更。
- **顺手收敛**：`ProductRuntime.providers` 并行合并留下的**重复定义**（ruff F811）已归零。

### 测试

- `test_webui` **64** · `test_webui_sidebar` **5** · 全量 **101/101**（含新守卫与其红/绿测试）。

## 0.29.0（2026-09-28 发布——Forgejo 自托管——功能批——W-UI7 正式升级）

**缓存纪元：无**。相对 0.28.0：**工具面与系统提示词一致**（展示层）；
升级后 prompt cache **不失效**。

**升级注意（0.28.0 → 0.29.0）**：

- **工作区聚类侧栏**：按信任 roots 发现工作区；分组/折叠/置顶/搜索；
  `~/.deeparche/workspaces.json` 注册表；`/resume <ws_id>:<sid>` 跨区寻址；
- **顶栏**：上下文环（cost_info）、连接/SSE 状态、模型选择、密度/主题；
- **回合/工具**：TurnProcess 头（Worked for…）、ProcessGroup 分类折叠、
  ToolRow 变体图标；**停止按钮**（`POST /api/cancel`）；
- **Composer**：模式 chip、附件条、发送/入队；
- **右侧 dock**：可折叠；**成本面板**（独有能力）+ Files/Plan 壳；
- 队列/命令/审批/图片/SSE 等能力**只增不减**（能力底线 79 锚点锁定）。

### 测试

- `test_webui` **52** · `test_webui_sidebar` **5** · 全量 **99/99**。

## 0.28.0（2026-09-27 发布——Forgejo 自托管——功能批——W-UI6 交互内化）

**缓存纪元：无**。相对 0.27.2：**工具面（14）与系统提示词逐字节一致**（环境块
`Date:` 归一核对）——本版 = **W-UI6a–e WebUI 交互体系**（内化 dsh 语义；
展示层）；升级后 prompt cache **不失效**。

**升级注意（0.27.2 → 0.28.0）**：

- 新增 `static/ui-states.js` / `ui-blocks.js`（状态词汇与 DOM 单源；纯逻辑/落地分离）；
- 确认/选择/队列：**pending → resolved | stale**（与飞书 S6d 同词汇）；点击即改态+失败回滚；
- 命令面板：常用分节、滚入视野、失败+重试、当前值高亮、加载三态（防串台）；
- 工具卡：运行态属性化、折叠不回归；图片灯箱对话框（Esc/焦点归还）；
- 队列：编辑键盘、行级 busy、草稿跨渲染、**空收起**、面板优先单点判定；
- 窄屏：侧栏抽屉（sideToggle 可用）；密度策略 compact/normal；
- **能力底线回归套件**（79 条锚点）锁定成本/队列/图片/二级候选/SSE/审批/时间戳等；
- 无 `/api/*` 破坏性变化；零新 pip 依赖；历史 0.24.1/0.24.2 仍勿用。

### 产品（W-UI6a–e——2026-09-27）

- `product/webui/static/ui-states.js`：状态机/队列词汇/密度策略/菜单分节（纯逻辑）；
- `product/webui/static/ui-blocks.js`：applyState/applyRunState/applyArgsState/灯箱；
- `product/webui/static/app.js`：确认键盘（Enter/Esc+IME）、候选三态、
  工具运行态、草稿保持、窄屏抽屉、常用分节；
- locales：state.*/args.*/confirm.aria 等（zh/en 键一致）。

### 测试

- `test_webui` **48 项**（+W-UI6a–e 契约与能力底线）；全量双平台 **98/98**；
- 浏览器实测（桩模式）：面板/灯箱/抽屉/三态/密度截图见 `.tmp/wui6*_qa/`。

## 0.27.2（2026-09-27 发布——Forgejo 自托管——补丁——飞书卡片改态）

**缓存纪元：无**。相对 0.27.1：**工具面（14 个工具）逐项一致**；**系统提示词逐字节
一致**（环境块 `Date:` 行按日动态——核对时已归一）——本版 = **S6d 飞书卡片改态**
（对齐 WebUI 卡状态机 pending → resolved / stale）；升级后 prompt cache **不失效**。

**升级注意（0.27.1 → 0.27.2）**：

- 飞书卡片**改态接线**：点击受理 → `PATCH /im/v1/messages/:message_id` 改卡为
  只读「**已选择：X**」（无按钮）；**超时** → 「已超时」（按拒绝/取消）；
  **停机/会话结束**（`close()`）→ 「已作废」；**过期/停听后回传**仍进
  `handle_card_action` → 该卡改失效态 + 文案「已失效（已超时/已处理/已作废）
  ——本次点击已忽略」——**消除平台「回调服务未在线」的常驻可点面**
  （应用离线窗口内为平台行为——应用侧边界）；
- 改态失败降级链：原卡派生 → 最小状态卡 → 文本收口（`card_patch` /
  `card_patch_fail` 计数可见）；选择卡同构（已选/非法/超时）；
- 出站面新增 `FeishuClient.update_card`（`transport.patch_json`——POST/PATCH 单一
  骨架；token 失效自愈；零新依赖）；
- 无 flag/配置键破坏性变化；`/api/*` 契约不变；
- 历史：0.24.1/0.24.2 勿用；0.25.0/0.26.0/0.26.1/0.27.0/0.27.1 可用。

### 产品（S6d——飞书卡片改态；2026-09-27）

- `product/feishu/transport.py`：`_json_request`（POST/PATCH 共用）+ `patch_json`；
- `product/feishu/send.py` / `client.py`：`update_card`（PATCH 卡片消息——出站单源）；
- `product/feishu/cards.py`：`resolved_card`（原卡派生：保留正文、**移除按钮**、附
  结论行）/ `state_card`（最小状态卡）；
- `product/feishu/inbound.py`：`decision_word`（展示词单源）· 待决态 `state`
  （answered/stale——首次为准）· `_patch_card`/`_patch_state`/`_finish_confirm_card`/
  `_finish_select_card`/`_notice_stale_click`（**五处同源收口**：点击/文本/超时/
  停机/过期再点）· 卡片消息 id 记忆（send_card 返回值）；
- 能力矩阵 feishu 行补「改态」说明；`docs/渠道能力矩阵-20260927.md` 同步。

### 测试

- `test_feishu_cards` **14 项**（+4：点击即改卡+过期再点 · 超时改态+再点 ·
  改态失败降级 · 停机改态）；`test_feishu_inbound` **10 项**；
  `test_channels` **8 项**；`test_webui` **42 项**；全量双平台 **98/98**；
  ruff + 四检查（功能树无漂移）；安装版：CLI S1–S4 · `web` 起停 · 飞书 mock
  改态 e2e（见发行记录）。

## 0.27.1（2026-09-27 发布——Forgejo 自托管——补丁——飞书卡片真端点接线）

**缓存纪元：无**。相对 0.27.0：**工具面（14 个工具）逐项一致**；**系统提示词逐字节
一致**（环境块 `Date:` 行按日动态——核对时已归一）——本版 = **S6c 飞书卡片真端点
接线**（S6 骨架落地）；升级后 prompt cache **不失效**。

**升级注意（0.27.0 → 0.27.1）**：

- 飞书渠道（`feishu`）：**确认/选择卡真端点接线**——待决工具审批
  （`_ask_confirm`）与命令确认（`ctx.confirm`）出站 `confirm_card`、命令选择
  （`ctx.select`——`/model` 无参、`/resume` 无参等）出站 `select_card`（经既有
  `FeishuClient.send_card` 出站单源）；
- **回传**：`card.action.trigger`（长连接 v2）→ `parse_card_action_event` →
  `handle_card_action` → **与 WebUI confirm/select 同一决策面**（approve/deny/
  remember；选项值白名单；**同一 id 只受理一次**；超时 → deny/取消）；
- 飞书**业务命令**（`/命令` 且命中注册表）经 `KIND_COMMAND` 同队列（渠道平级；
  未知命令按普通文本——不吞消息）；
- 卡片发送失败 → **文本回退**（原文本确认/选项值回复路径保留）；停机 → 待决
  可见收口（确认 deny / 选择取消）；
- 能力矩阵：feishu `card` → **`full`**（skeleton 档移除——见
  `docs/渠道能力矩阵-20260927.md`，文档与常量逐字一致）；
- 无 flag/配置键破坏性变化；`/api/*` 契约不变；
- 历史：0.24.1/0.24.2 勿用；0.25.0/0.26.0/0.26.1/0.27.0 可用。

### 产品（S6c——飞书卡片真端点接线；2026-09-27）

- `product/feishu/inbound.py`：`EVENT_CARD_ACTION` / `parse_card_action_event`
  （chat 兜底 + ref_id 幂等键）· `handle_card_action`（confirm/select 决策 +
  幂等 + `card_stale` 可见计数）· `_ask_confirm` / `_make_command_confirm` /
  `_make_select`（出站卡片 + 队列等待 + 文本回退）· 业务命令路由
  （`_is_command`/`_submit_command`/`_consume_command`——与 WebUI 同构）·
  `close()` 待决收口；
- `product/feishu/cards.py`：`confirm_card(body=…)` 正文覆盖 + 空 `tool_name`
  省略工具行（命令确认）；
- `product/orch/channels.py`：feishu `card` → `full`（`CAPABILITY_CARD_SKELETON`
  移除——card 二档）。

### 测试

- `test_feishu_cards` **10 项**（+5：回传解析契约 · 审批 e2e+幂等 · 选择 e2e+
  超时/非法取消 · 卡片失败文本回退 · 命令确认卡）；`test_feishu_inbound`
  **10 项**（确认断言改为「出站卡片」）；`test_channels` **8 项**；
  `test_webui` **42 项**；全量双平台 **98/98**；ruff + 四检查（功能树无漂移）；
  安装版：CLI S1–S4 · `web` 起停 · 卡片接线 mock e2e（见发行记录）。

## 0.27.0（2026-09-27 发布——Forgejo 自托管——SSE 事件流 + 渠道正式化）

**缓存纪元：无**。相对 0.26.1：**工具面（14 个工具）逐项一致**；**系统提示词逐字节
一致**（环境块 `Date:` 行按日动态——核对时已归一）——本版 = 累计批 **S5**（SSE 事件流 +
探测工具入库）与 **S6**（渠道正式化）；升级后 prompt cache **不失效**。

**升级注意（0.26.1 → 0.27.0）**：

- **事件流 SSE（S5）**：新增 `GET /api/events/stream`（text/event-stream）——
  与 `/api/events` **同源同游标**；断线续传（`Last-Event-ID` 头或 `?since=`——
  取较大者，零重放）；15s 心跳；游标早于窗口发 `event: truncated`。前端**优先
  SSE**，失败回退既有 250ms 轮询（未开启/CLOSED 立即回退；曾开启容忍 2 次闪断）；
- **渠道正式化（S6）**：新增 `ChannelAddress`（kind/id/extra + `to_handle`）与
  `ChannelConverter` 转换协议（native→payload/地址——**入站仍只经 `InputQueue`**）；
  能力矩阵**常量单源**（cli/webui/desktop/feishu——详见
  `docs/渠道能力矩阵-20260927.md`，文档与常量逐字一致）；飞书卡片模板骨架
  （`product/feishu/cards.py`——契约+mock，**真端点后置**：当前确认仍走文本应答）；
  `feishu_notify__send`（tool——出站通知）≠ `feishu`（channel——入站会话）命名不互通；
- **工具脚本入库**：`scripts/probe_multimodal.py`（多模态能力探测——stdlib only；
  **不进 wheel**，与 `run_all_tests.py` 同级）+ `docs/多模态能力矩阵-20260927.md`；
- 无 flag/配置键破坏性变化；`/api/*` 契约不变（新增流式端点——兼容）；
- 历史：0.24.1/0.24.2 勿用；0.25.0/0.26.0/0.26.1 可用。

### 产品（S5——SSE 事件流；2026-09-27）

- `server.py`：`events_wait` 推送基元（与 `events_since` 同锁同源）· `_publish`
  唤醒 · `request_stop` 唤醒（有界 acquire——信号处理器安全）· `_sse_response`
  （retry/id/data/心跳/truncated 帧）· 路由 `/api/events/stream`
  （`Last-Event-ID` 与 `since` 取较大）；
- `app.js`：`startEvents/startSSE/startPolling/applyEvents`（SSE 优先 + 回退轮询 +
  共享游标防双消费 + truncated 命名事件）；i18n 词条 `stream.sse_fallback`；
- 浏览器实测：干净页仅 stream 无轮询 · 流式增量 25→33 字符/800ms · 拦截 stream
  → `[FAILED]` → 立即 250ms 轮询 + 可见提示（「实时流不可用——已回退 250ms 轮询」）。

### 产品（S6——渠道正式化；2026-09-27）

- `channels.py`：`ChannelAddress` + `ADDRESS_*` + `parse_handle` +
  `ChannelConverter`（Protocol）+ `ChannelCapability` + `CHANNEL_CAPABILITIES` +
  `render_capability_matrix_md`（能力矩阵常量单源）；
- `feishu/inbound.py`：`EventInfo.address`（p2p→dm；群/未知→channel——
  会话键不变——存量映射零破坏）；
- `feishu/cards.py`（新）：`confirm_card` / `select_card` / `parse_card_action`
  （决策值 approve/deny/remember；选项分块 ≤5；经 `send_card` 出站单源）；
- `docs/渠道能力矩阵-20260927.md`（矩阵文档——与常量逐字一致，测试锚）。

### 测试

- 全量 **98/98**（+`test_feishu_cards` 新套件）；`test_webui` **42**；
  `test_channels` **8**；`test_feishu_cards` **5**；feishu 四套回归全绿；
  双平台（Windows **98/98** · WSL **98/98**）；ruff + 四检查（功能树 137 模块）；
  安装版浏览器：SSE 主路径（网络仅 stream 无轮询）· 拦截回退可见提示 ·
  `/` 面板 hit-test · 回合头/尾时间戳（截图 `qa-0270-*`）。

## 0.26.1（2026-09-27 发布——Forgejo 自托管——补丁——S1 用户消息 ts 修正）

**缓存纪元：无**。相对 0.26.0：**工具面（14 个工具）逐项一致**；**系统提示词逐字节
一致**（环境块 `Date:` 行按日动态——核对时已归一）——本版 = **S1b ts 语义修正**
（user 消息 ts = 发送/入队时刻）+ 事件链 ts；升级后 prompt cache **不失效**。

**升级注意（0.26.0 → 0.26.1）**：

- 修复（0.26.0 发行闸门发现）：慢回合下「实时头=开始时刻、刷新后头=收尾时刻」
  不一致——user 消息 `ts` 改为**入队/收到时刻**（队列入队单源打点；直接调用取
  `run_turn` 收到时刻）；**已有 ts 一律不重写**；存量无 ts 仍显示「—」；
- `user_text` 事件（queued/active）带 `ts`（前端优先事件 ts，缺省本地 now）；
- 无 flag/配置键变化；`/api/*` 契约不变（事件字段**新增** ts——向后兼容）；
- 历史：0.24.1/0.24.2 勿用；0.25.0/0.26.0 可用；**0.26.0 不改**（版本不可变）。

### 修复（S1b——ts 语义；2026-09-27）

- `product/orch/input_queue.py`：user_text 入队即打 `ts`（`utc_now_iso` 单源；
  setdefault 不覆盖）；`EnqueueResult.ts`；`start` 审计带 ts；
- `orch/turn.py`：`run_turn(user_ts=…)`（缺省=收到时刻）+ `finalize_turn(user_ts=…)`
  写入 user 消息（`stamp_message` 已有不覆盖）；
- `orch/runtime.py` / `product/api/runtime.py` / `product/cli/{queue_wiring,repl}.py`：
  payload ts 全链透传（WebUI/CLI/飞书同源）；
- `product/webui/server.py`：queued/active `user_text` 事件带 ts；前端 `ev.ts`
  优先（零 JS 改动——既有 `ev.ts || new Date()`）。

### 测试

- `test_input_queue` **7 项**（+入队 ts 契约）；`test_webui` **41 项**（+慢回合
  ≥2s：user.ts < assistant.ts + 事件链 ts==存储 + 预置不改写 + 存量「—」）；
  全量 **97/97**；安装版浏览器：慢回合头=开始（实时==刷新）· 尾=完成+耗时 ·
  用户行 ts（截图 `qa-0261-*`）。

## 0.26.0（2026-09-27 发布——Forgejo 自托管——展示/语义批 S1–S4）

**缓存纪元：无**。相对 0.25.0：**工具面（14 个工具）逐项一致**；**系统提示词逐字节
一致**（环境块 `Date:` 行按日动态——非本版引入，核对时已归一）——本版 = 累计
**展示/语义批 S1–S4**（时间戳 / 审批语义 / 会话重放与二级候选 / 图片粘贴上传）；
升级后 prompt cache **不失效**。

**升级注意（0.25.0 → 0.26.0）**：

- 无 flag/配置键破坏性变化；`/api/*` 新增（不破坏旧路径）：
  `GET /api/args`（命令参数候选）、图片上传与 `/media/<file>` 存取（本机内容寻址）；
- **审批/选择默认无限等**（None）——与 CLI 对齐；超时只经 `[webui]` toml 显式配置
  （WebUI 侧门 flag 已删）；选择卡 resume 同构（刷新/切会话可重建）；
- **图片进消息体**：`user_text` 可附 `images`（S1c schema——`path/mime/bytes`），
  存于本机 `.deeparche/media/`（**内容寻址** sha16 去重）；图片**不进** LLM 消息
  （请求面不变）；上传仅 data:image base64 + magic 判定（SVG 拒收）+ `nosniff`；
  上限 5MB/8 图（可见拒绝；失败保留附件）；
- **消息含时间戳**：`ts` 为 ISO8601 显式 Z（存储）；CLI/WebUI 转本地展示
  「YYYY-MM-DD HH:MM:SS」；存量消息无 `ts` 显示「—」（不重写历史）；
  `ts` 不进 LLM 消息；**回合头=开始时刻、尾=完成时刻+耗时**（`duration_ms` 落盘）；
- 历史：0.24.1/0.24.2 勿用；0.25.0 为上一可用版。

### 产品（S1–S4——时间戳/审批/重放/图片；2026-09-26/27）

- **S1 时间戳**（`orch/messages.stamp_ts` 单源）：turn 五处 + 压缩标记落
  `ts`（ISO8601 显式 Z）；CLI/WebUI 本地展示；存量「—」；**ts 不进 LLM 消息**
  （缓存安全实测）；
- **S2 审批语义**：审批/选择**默认无限等**（None；实测 115s 仍 pending）+ 防重复
  提交 + 停机可见收口；超时**只读 toml**（`[webui]`；侧门 flag 已删）；选择卡
  resume 同构；顶栏「N 待决」徽章；
- **S1b/S1c 布局与补强**：回合头=开始时刻；尾=完成时刻+耗时（进行中「已 Ns」
  1s 刷新）；用户行=发送时刻（CLI 对等：历史前缀含耗时 + 实时尾行）；
  `duration_ms` 落盘（run_turn t0→assistant 消息；turn_end 同源）；消息**稳定 id**
  （`stamp_message` 单源）；附件 schema 预留（images/files 按存在透传）；
  **队列空态收起**（消费无事件——随状态收口）；**ScrollDownButton**
  （上滚出现/点击回底）；**流式光标**（终态去除）；
- **S3 切会话自动重放 + 命令二级候选**：`applyState` 会话变化检测（首帧跳过）+
  `pullHistory` 防抖/幂等（`/resume` 不刷新即见、不翻倍；`/new` 清空不回放）；
  `CommandDef.args_source`（默认 none）+ `command_args.resolve_args` **唯一候选源**
  （sessions/models/providers）+ `GET /api/args` + WebUI 面板二级候选（过滤/点击
  补全）+ CLI 三分支同源复用（保留 TTL 缓存）；
- **S4 图片粘贴/上传**：composer 粘贴（image/*）+ 上传按钮（File API 多选）→
  chip（缩略图/放大/×移除）；发送随 `user_text` 附 `images` → 消息内联 +
  历史回放；存储**内容寻址** `.deeparche/media/<sha16>.<ext>`（去重）；上传仅
  data:image base64 + **magic 判定**（SVG 拒收）+ `nosniff` + 严格文件名白名单
  （无穿越）；上限 5MB/8 图（可见拒绝；失败保留附件）；图片**不进 system/tools**。

### 测试

- `test_webui` **40 项**（S1/S1b/S1c/S2/S3/S4 契约）；`test_completer` **10 项**
  （二级候选同源）；`test_cli_integration`（时间戳/耗时对等 + `--exec`）；全量
  **97/97**；浏览器验收：回合头开始时刻 + 尾「完成+耗时」· 队列 depth=0 不显示 ·
  `/resume ` 二级候选 · 上传 1 图 → 消息内联 → 刷新仍在 · `/` 面板 hit-test。

## 0.25.0（2026-09-26 发布——Forgejo 自托管）

**缓存纪元：无**。相对 0.24.3：**工具面（14 个工具）逐项一致**；**系统提示词逐字节
一致**（环境块 `Date:` 行按日动态——非本版引入，核对时已归一）——本版 = **W-UI4**
（队列可见可控 / 回合包裹 / 富渲染 + 渲染|源码切换）；升级后 prompt cache **不失效**。

**升级注意（0.24.3 → 0.25.0）**：

- 无 flag/配置键变化；`/api/*` 新增（不破坏旧路径）；
- **包体变化（实测——安装包内经压缩）**：wheel 987,004 → **1,746,986 B
  （+0.72 MiB）**；sdist 2,460,973 → **3,233,773 B（+0.74 MiB）**——来源
  `static/vendor/mermaid.min.js`（**未压缩 2,571,900 B**；11.4.1；MIT）；**惰加载**：
  仅出现 `mermaid` 围栏时注入，首屏不受影响；
- 记忆：渲染|源码切换偏好默认页内（可选 `localStorage`）；**默认仍为渲染**。
- 历史：**0.24.1 / 0.24.2 勿用**（卡压扁 / 消息列缩宽）；0.24.3 为上一可用版。

### 产品（W-UI4——交互与显示；2026-09-26）

- **W-UI4a 队列可见可控**：`InputQueue.list_pending/update_text/remove`（仅
  pending 业务项；in_flight 拒绝；控制消息不入列表；审计
  `queue_update`/`queue_remove`）+ `GET/PATCH/DELETE /api/queue`（单源）+
  队列浮窗（改/删/hit-test 不裁剪；「已排队 N 条」）+
  **阶段语义**（入队 `phase:"queued"` 不进线程；消费开始（`start`
  审计）`phase:"active"` 开回合——**不制造假并行**）+ `payload_text` 单源；
- **W-UI4b 回合包裹 + 流式丝滑**：每回合 `.turn`（头：序号/耗时/状态；
  user 段；stream 段），工具/思考/命令/确认挂入当回合；
  轮询 600→**250ms** + `requestAnimationFrame` 合并 + **增量文本追加**
  （delta 期不跑 md 渲染；终态一次性转）+ **stick-to-bottom**（仅用户
  在底部跟随）；
- **W-UI4c 富渲染 + 视图切换**：**可渲染块工具条「渲染|
  源码|复制」，默认渲染**（同块切换保源码字节；失败
  → 自动落源码 + **原因条**；页内记忆）；MD P0（标题/列表/任务/
  引用/表格/链接/图片/删除线——escape-first + http(s) 白名单）；
  代码块（语言标签 + 复制 + 横滚）；**Mermaid 11.4.1 vendor**（锁版本；
  MIT；惰加载；`securityLevel:"strict"`；渲染串行化）；思考折叠；
  工具状态色；**公式 P2 显式不选型**（占位块）。

### 测试

- `test_webui` **36 项**（+W-UI4a/4b/4c 契约）；`test_input_queue` **6 项**（+队列管理）；
  全量双平台 **97/97**；浏览器验收：队列浮窗（改/删/hit-test）·
  回合包裹·流式增量·md/mermaid/公式·切换保字节·
  失败落源码·XSS 不执行。

## 0.24.3（2026-09-26 发布——Forgejo 自托管——补丁——W-UI3a 完整版）

**缓存纪元：无**。相对 0.24.0/0.24.1/0.24.2：**工具面（14 个工具）逐项一致**；
**系统提示词逐字节一致**（环境块 `Date:` 行按日动态——核对时已归一）。

> ⚠ **0.24.1 / 0.24.2 勿用**（版本不可变——不删除，以新补丁修正）：
> - **0.24.1**：`.confirm{overflow:auto}` 在 flex 列被压扁（实测卡高 32px、审批三键不可用）；
> - **0.24.2**：居中修复副作用——消息列缩到内容宽（各消息左缘不一致）；
> - 请使用本版 **0.24.3**（防压扁 + 同轴居中且**各列左缘一致** + 面板全量滚动）。

### 修复（W-UI3a 完整版——审批/布局可见性；2026-09-26）

- **确认/选择卡不压扁**：`flex-shrink:0`（`f9025f1`）+ **`min-height:120px`** 兜底——
  长会话（60 条消息）实测卡高 **347px**、三键（允许/拒绝/记住）均在卡内且
  **hit-test 可点**；`sticky` 操作条与 `.confirm-args` 内滚保留；
- **内容与输入框同一中轴且各列左缘一致**：`.msg` / `.meta-line` /
  `.composer-box` / `.confirm` / `.cmd-palette` / `.cmd-row` 统一
  `max-width + width:100% + margin-inline:auto`（单源写法）——1280×800 与
  1920×1080 实测：消息列左缘唯一值、宽 920 · 确认卡宽 640，
  msg/box/confirm 中心同轴（±5px）；
- **命令面板全量 + 限高滚动**：`paletteMatches()` 取消 12 项截断（注册表
  **28 项全量**）；`.cmd-palette{max-height:min(40vh,420px);overflow-y:auto}` + 滚动条对齐
  thread——实测可滚到末项（`/tools`），面板中心 hit-test 命中。

### 测试

- `test_webui` **33 项**；全量双平台 **97/97**；
  浏览器验收（装机版）：长会话确认卡三键可见 + `/` 全量可滚 +
  同轴截图（1280×800 / 1920×1080）+ 工具卡折叠/展开 + `/help`。

## 0.24.2（2026-09-26 发布——Forgejo 自托管——补丁）

**缓存纪元：无**。相对 0.24.0/0.24.1：**工具面（14 个工具）逐项一致**；**系统提示词
逐字节一致**（环境块 `Date:` 行按日动态——非本版引入，核对时已归一）。

> **⚠ 0.24.1 勿用**：0.24.1 的 `.confirm{overflow:auto}` 使确认/选择卡在
> **长会话（flex 列满时）被压扁**（实测卡高 32px、审批三键不可用）——
> 请使用 **0.24.2**（本版）。

**升级注意（0.24.1 → 0.24.2）**：纯展示层修复——无 flag/配置键/依赖变化，
`/api/*` 契约不变。

### 修复（W-UI3a——审批/布局可见性；2026-09-26）

- **确认/选择卡不再压扁**：`.confirm{flex-shrink:0}`（`f9025f1`）+
  **`min-height:120px` 兜底**（长会话里头/参/因/三键完整可见可点）；
  `.confirm-actions` sticky 与 `.confirm-args` 限高内滚保留；
- **内容与输入框同一中轴**（宽屏）：`.msg` / `.meta-line` / `.composer-box` /
  `.confirm` / `.cmd-palette` / `.cmd-row` 统一 `margin-inline: auto`（单源写法；
  确认卡去掉 `margin-left: 86px` 偏移）；
- **命令面板全量 + 限高滚动**：`paletteMatches()` 取消 12 项截断（注册表全量
  进入）；`.cmd-palette{max-height:min(40vh,420px);overflow-y:auto}` + 滚动条样式
  对齐 thread（可见、细）。

### 测试

- `test_webui` **33 项**（+1：`test_wui3a_layout_centering_and_palette_full`——防压扁/
  同轴居中/面板全量滚动）；全量双平台 **97/97**；
  浏览器验收：全量面板（28 项，可滚）+ hit-test + 长会话确认卡三键
  可见 + 居中截图（1280×800 / ≥1920）。

## 0.24.1（2026-09-26 发布——Forgejo 自托管——补丁）

**缓存纪元：无**。相对 0.24.0：**工具面（14 个工具）逐项一致**；**系统提示词逐字节
一致**（环境块 `Date:` 行按日动态——非本版引入，核对时已归一）——本版 = **W-UI2**
（纯展示层：命令面板可见 + 工具卡折叠/滚动 + 选择卡/确认卡约束）；升级后
prompt cache **不失效**。

**升级注意（0.24.0 → 0.24.1）**：

- **纯展示层修复**：无 flag/配置键/依赖变化，`/api/*` 契约不变；
- **修复用户可见缺陷**：
  （U1）WebUI 输入 `/` 的候选悬浮窗此前被 `.composer-box{overflow:hidden}`
  **裁剪**（布局在、人眼不可见——hit-test 也打不到）——现挂到无裁剪的
  `.composer`；（U2/U4/U5）工具卡**可折叠**（默认摘要行、结果到达展开一次；
  展开体 72–360px 内滚）；（U3）选择卡多选项**换行 + 限高滚动**（不再被
  压扁）；（U6）确认卡长参数**内滚** + 操作条 **sticky**（三键始终可见）；
  （U7）工具行**单列**（不再占 72px 空角色栏）；（U8）输入区 **autoGrow**（≤160px）；
  （U9）面板 **listbox/option** a11y 语义；（U10）层叠 **z-index token**（`--z-sticky/panel/overlay`）。

### 产品（W-UI2：前端层叠与卡片——2026-09-26）

- `static/app.js`：`paletteHost()`（面板挂 `.composer`——禁进 `overflow:hidden`）、
  `setCollapsed`/`addToolCard`/`renderToolResult`（折叠语义 + `aria-expanded` + 键盘）、
  `autoGrow()`、面板 a11y（`aria-activedescendant`/`aria-selected`）；
- `static/style.css`：`:root` 层叠/几何 token；`.cmd-palette`（基 `.composer`）、
  `.tool-body`、`.select-options`、`.confirm-args`/`.confirm-actions`、textarea 高度；
- `locales/{zh-CN,en}.json`：`tool.expand`/`tool.collapse`（键集一致）。

### 测试

- `test_webui` **32 项**（+1：`test_wui2_visual_layering_and_cards`——挂点/折叠语义/
  选择卡滚动/autoGrow/a11y/z-token）；**视觉验收**：hit-test（面板中心命中
  面板内节点）+ 截图（`qa-wui2-01…06`）；全量双平台 **97/97**。

## 0.24.0（2026-09-26 发布——Forgejo 自托管）

**缓存纪元：无**。相对 0.23.1：**工具面（14 个工具）逐项一致**；**系统提示词逐字节
一致**（环境块 `Date:` 行按日动态——非本版引入，核对时已归一）——本版 = **W-UI1**
（web 可中断 + `/help` 三端同源 + `/` 命令面板）；升级后 prompt cache **不失效**。

**升级注意（0.23.1 → 0.24.0）**：

- **无破坏性变更**：无 flag 变化、无配置键变化、无依赖变化；
- 新能力：`/help` 现为**注册表命令**（CLI 交互、`--exec "/help"`、WebUI
  三端同源）；WebUI 输入 **`/` 弹出命令面板**（名称+说明；
  点击 / Tab / 方向键插入）；`GET /api/commands` 开放命令目录
  （与命令分发同一注册表——禁两套命令表）；
- **安全相关修复（R1）**：`deeparche web` 路径之前**跳过控制台模式
  复位**——若上次进程非正常退出遗留 raw 模式，Ctrl+C 不再
  产生 SIGINT（WebUI “无法打断 / 终端锁死”体感）；现：主入口委托前
  复位 + serve 启动复位（单一实现 `product/orch/console.py`）+ **stop 事件
  第二通道**（信号不可达仍能优雅停止）。

### 产品（W-UI1：R1/R4/R6–R8——2026-09-25）

- **R1 可中断**：`cli/main.py` 的 `_reset_console_mode()` 前移到 web 委托
  之前；新增 `product/orch/console.py`（CLI/WebUI 单源）；`webui/server.py::serve()`
  启动复位 + stop 事件监视线程；
- **R4/R5**：`/help` 入 `CommandRegistry`（`actions/base.cmd_help`；列注册表
  命令 + CLI 本地段）；删除 `print_help` 与 REPL 本地 `/help` 分支
  （单源）；未知命令文案指向真实能力（「/help 查看全部命令」）；
- **R6–R8**：`GET /api/commands`（registry 单源）+ WebUI `/` 命令面板
  （过滤/插入；无参命令交互仍走 C4a 选择卡）+ `commands.title` 词条；
- **文档**：`docs/extending.md` 命令面与 WebUI 启停节同步（R1 机制、
  `/help` 三端同源、`/` 面板）。

### 测试

- `test_webui`（+4：P1 复位顺序/事件通道/端口释放、P1 真实 SIGINT进程
  （POSIX/WSL）、P2/P3 `/help` 与 `commands` API/前端锚点）；
  `test_cli_integration`（`--exec "/help"`——27 项）；`test_completer`（/help 三方一致）；
  `test_api`（命令表 23）；全量双平台 **97/97**。

## 0.23.1（2026-09-25 发布——Forgejo 自托管——补丁）

**缓存纪元：无**。相对 0.23.0：**工具面（14 个工具）逐项一致**；**系统提示词逐字节
一致**（环境块 `Date:` 行按日动态——非本版引入，核对时已归一）——本版 = **缺陷修复 + H1**（headers
占位符渲染 = 传输层，不进消息字节）；升级后 prompt cache **不失效**。

**缺陷修复（重要——0.23.0 已发版本含此缺陷）**：

- **CLI `[agent] provider` 配置被忽略**（C4b 命令面收束回归）：
  删除 `--provider` 后 CLI 曾硬置 `args.provider = None`——
  `[agent] provider` **配置链被跳过**，缺省供应商落到注册表第一个（实测：
  配置指定被无视、真实请求命中其他供应商）。修复：恢复 argparse 时代语义
  （`args.provider = session_defaults.agent_provider or None`）；服务面
  （ProductRuntime）`default_provider` 同链**未受影响**。守卫：
  `test_config_sync`（契约）+ `test_cli_integration`（用例）。

**升级注意（0.23.0 → 0.23.1）**：

- **无破坏性变更**：无 flag 变化、无配置键变化、无依赖变化；
- 新能力（H1）：`[providers.<id>.headers]` 值支持 `${ENV}` 与
  `{占位符}` **单串混合**（如 `"x-session-id" = "{session_id}"`）——
  **未用占位符的配置行为逐字节不变**（静态头走既有时序）；
  未注册占位符 / 缺失环境变量 → 请求前**显式报错**（键路径 +
  `docs/extending.md「模板占位符」`指路）。

### 修复

- CLI 缺省供应商配置链（`[agent] provider`）——C4b 回归；
  守卫测试两处（契约 + 用例）。

### 产品（H1 统一模板占位符——2026-09-25）

- **唯一 render 入口**：`product/orch/template.py`——`PlaceholderRegistry` /
  `RenderContext` / `render`；`${ENV}` 与 `{name}` 单串混合、`{{`/`}}` 转义、
  **单遍渲染**（替换值不二次展开）、未知名 → `ValueError`（键路径 + 文档指路）；
- **注册表 P0+P1 = 17 项**：session（`session_id`/`parent_session_id`/
  `uuid_session`/`provider_id`/`model`/`agent_name`）、process（`work_dir_name`/
  `run_id`/`app_version`/`hostname`/`username`）、per_call（`uuid`/`nanoid`/
  `random_hex`/`unix`/`iso_time`/`date`）——三级稳定性语义；
- **headers 请求前渲染**：含占位符 → **每请求**渲染（`extra_headers`——
  per_call 值可变）；静态头走既有时序（零变化）；`/provider` `/model`
  `/resume` 切换后渲染器随会话继承；
- **子代理**：`{session_id}` = **自身** id、`{parent_session_id}` = 父会话
  （模型覆盖路径与继承路径均适用；FallbackLLM 链为父会话共享对象——
  边界已文档化）；
- **文档**：`deeparche.example.toml` 占位符表 + `docs/extending.md` §15
  「模板占位符」（规则/稳定性表/边界）——与注册表由测试**机械核对**。

### 测试

- `test_template` **10 项**（新增：混合/转义/未知名/稳定性/Mock SDK 提取
  的请求级 headers/三层透传/子代理重绑/文档同源）；
- `test_cli_integration` **26 项**（+1：`[agent] provider` 配置链守卫）；
  `test_config_sync`（契约守卫更新）；全量双平台 **97/97**。

## 0.23.0（2026-09-25 发布——Forgejo 自托管）

**缓存纪元：无**。相对 0.22.0，**工具面（14 个工具）逐项一致**（机械核对：0.22.0
冻结源 vs 本版——工具哈希全同、逐工具无差异）；**系统提示词逐字节一致**（环境块
`Date:` 行按日动态——**非本版引入**，核对时已归一）。本版为 **C4 命令面收束**
（CLI：`--exec` ≡ `/xxx`、旧平行 flag 删除；WebUI：单输入框 + 选择卡）——不触碰
系统提示词 / 工具 schema；升级后 prompt cache **不失效**（除既有日期行行为）。

**升级注意（0.22.0 → 0.23.0）——破坏性变更：7 个旧平行 flag 已删除（直接替换，
无弃用别名）**：

| 删除 | 迁移（等价写法） |
|---|---|
| `--session-id <id>` | `--exec "/resume <id>"` |
| `--agent <name>` | `--exec "/agent <name>"` |
| `--provider <id>` | `--exec "/provider <id>"`（或配置/预设） |
| `--model <name>` | `--exec "/model <name>"`（或配置/预设） |
| `--thinking` / `--no-thinking` | `--exec "/thinking …"`（`--thinking-effort` 保留） |
| `--max-turns <n>` | `--exec "/max-turns <n>"` |
| `--auto-title` | 配置 `[model_calls.title]`（默认开——配置即开关） |

- **`--exec <命令>`**：可重复、按 **argv 顺序**执行、与交互输入 `/xxx` **同一
  CommandRegistry / 同 handler**；可与 `--task` 混排（示例：
  `deeparche --exec "/resume <id>" --task "继续" --exec "/cost"`）；未知命令 →
  可见报错 + 退出码 2；
- **WebUI 单输入框**：`/` 开头 = 命令（与 CLI 同规矩），其余 = 消息（原独立
  命令框删除）；命令的选择器（如无参 `/resume`）→ **页内选择卡**——
  **60 秒未选择 = 取消**（不替用户选）；`--select-timeout` 可配；
- 无 TTY 时：CLI 选择器 → **可见取消**（不挂死）；确认卡 → 可见默认拒绝（既有）；
- 默认安装依赖**不变**；配置目录与会话文件兼容保留；文档/示例/错误提示已同步
  迁移写法（README、`deeparche.example.toml`、ARCHITECTURE、`/model` 提示）。

### 产品（C4 命令面收束——2026-09-24/25）

- **CLI 收束**：删除 `--session-id`/`--agent`/`--provider`/`--model`/
  `--thinking`/`--no-thinking`/`--max-turns`/`--auto-title`（**无弃用别名**）；
  新增 **`--exec`**（`action="append"`；与 `/xxx` 同一分发实现
  `_dispatch_business_command`）；`--help` 分组（任务与命令/模型参数/
  展示与压缩/凭证）+ 示例 + 同源说明；内部属性契约保留（None/False
  = 未显式 → 配置链）——装配/命令/横幅行为不变；脚本模式命令中的
  `request_run`（如 `/revert` 重放）接一轮有状态回合；
- **同源单一性**：`_ordered_steps`（argv 顺序单一真源）+
  同 registry/handler 契约测试；无 TTY 选择器取消；旧 `_repl_loop`
  与脚本模式共用命令分发；
- **WebUI**：单输入框（`/` 分流）与选择卡（`select_request`/
  `/api/select`/`select_resolved`；`pending_select` 状态面可重建；超时=取消；
  词条 zh/en）；`--select-timeout`；与确认卡同视觉语言；
- **文档同步**：README（根/包内）与 `deeparche.example.toml` 的启动示例/
  映射表、ARCHITECTURE.md 两处、`/model` 错误提示——均改为
  命令面写法（消除已删除 flag 的残留指引）。

### 测试

- `test_webui` **28 项**（+1：C4a 单输入框 `/` 分流 + 选择卡 + 超时取消）；
  `test_cli_integration` **25 项**（+1：`--exec` ≡ `/cost` 同 handler + argv 顺序
  单源 + 未知命令 rc=2）；`test_config_sync`（`add_argument` 守卫：7 个旧
  flag 全删 + `--exec` 在位）；全量双平台 **96/96**。

## 0.22.0（2026-09-24 发布——Forgejo 自托管）

**缓存纪元：无**。相对 0.21.0，**工具面（14 个工具）逐项一致**（机械核对：0.21.0
冻结源 vs 本版——工具哈希全同、逐工具无差异）；**系统提示词逐字节一致**（环境块
`Date:` 行按日动态——**非本版引入**，核对时已归一）。本版为 **WAL 轮转（分段归档
——非删账）** + **`deeparche web` 友好启动（入口单一）**——不触碰系统提示词 / 工具
schema；升级后 prompt cache **不失效**（除既有日期行行为）。

**升级注意（0.21.0 → 0.22.0）**：新增 `[session] wal_max_bytes`（默认 4 MiB；
`0` = 关闭轮转=单文件旧行为）——活跃段 ≥ 阈值 → **回合边界**封存归档段
`<id>.jsonl.N`（**非删账**：cost 账与未压实单元全保留）；新增主入口
**`deeparche web`**（`python -m deeparche.product.webui` **保留兼容**，同一实现）；
默认安装依赖**不变**；配置目录与会话文件兼容保留。

### 平台（WAL 轮转——分段归档，非删账）

- `[session] wal_max_bytes`（默认 4 MiB；`0` = 关闭轮转）；**回合边界切**（不在
  写入中途切）；活跃段 ≥ 阈值 → 封存 `<id>.jsonl.1`（既有归档顺移 `.1→.2`…，
  最旧编号最大）；
- **非删账**：cost 账**永不丢弃**；归档为**封存历史**（`compact` 只改活跃段——
  归档不改写）；`recover()`/`merge_messages()`/`cost_total()` 读**归档 + 活跃
  全段**（最旧在前）；
- 轮转失败 → 可见告警 + 下次回合边界重试；跨段序号连续（不重号）；归档清理属
  运维（手动删 `.jsonl.N` = 放弃对应审计段）。

### 产品（`deeparche web`——入口单一，多分发预留）

- **`deeparche web [--port|--host|--work-dir|--base-path|--stop|…]`**——CLI 子命令
  委托 `product/webui/__main__.main`（**与 `python -m deeparche.product.webui`
  同一实现**；禁止第二套 serve/启动语义——有源码守卫）；
- 启动横幅 **PID / URL / 停止方法**（先列 `deeparche web --stop`）；`web --stop`
  与 `-m … --stop` **同路径**（运行态文件 → `POST /api/shutdown`）；
- **多分发预留**：桌面 exe / 系统服务 / 多 wheel **只调本入口**（文档级——
  `docs/extending.md`）。

### 测试

- `test_session_journal` **13 项**（+3：轮转分段非删账/跨段合并/`wal_max_bytes`
  配置与非法值 + **回合级轮转 kill/resume Σ==tracker**）；`test_webui` **27 项**
  （+1：`deeparche web` ≡ `-m` 同源 + 轮转接线/文档锚点）；全量双平台 **96/96**。

## 0.21.0（2026-09-24 发布——Forgejo 自托管）

**缓存纪元：无**。相对 0.20.1，**工具面（14 个工具）逐项一致**（机械核对：0.20.1
冻结源 vs 本版——工具哈希全同、逐工具无差异）；**系统提示词逐字节一致**（环境块
`Date:` 行按日动态——**非本版引入**，核对时已归一）。本版为 **生成级 WAL + step
级成本（W12）** + **消息级恢复合并（W12b）** + **WebUI 启停/审批卡（U）**——
不触碰系统提示词 / 工具 schema；升级后 prompt cache **不失效**（除既有日期行行为）。

**升级注意（0.20.1 → 0.21.0）**：新增会话旁路文件 `sessions/<id>.jsonl`（生成级
WAL——崩溃可恢复 + step 成本审计账）；新增配置节 **`[session]`**
（`wal_fsync = interval|turn|always`（默认 interval）/ `journal_reasoning`
（默认 true））；默认安装依赖**不变**；配置目录与会话文件兼容保留。

### 平台（生成级 WAL + step 级成本——W12 2026-09-24）

- **生成级 WAL**（`orch.session.SessionJournal`——`sessions/<id>.jsonl` NDJSON
  旁路；快照 `<id>.json` 为压实权威）：**唯一 `append`**；关键单元
  （user/tool_call/tool_result/confirm/cost）即时写 + fsync；text/reasoning 段内
  批冲（段末 / 2s / 8KB）；**半行跳过 + 写前残行修复**（防截断残行与新记录拼接）；
  `compact` 丢弃 ≤水位非 cost 记录（**cost 账永不丢弃**）；kill 后 **≤1 单元丢失**；
  读面 `rt.journal`；`recover()`（半行/`interrupted` 补全/Σ 对账）；
- **step 级成本**：每次 LLM 调用逐步 `usage` 事件 → `llm.pricing.cost_of`
  （**唯一算钱入口**：上报优先 → 单价表；未定价 = 0.0 只记 tokens）→ WAL `cost`
  记录（step/usage/amount/model）；**Σ step == `CostTracker` 累计**（对账口径）；
  通道 C（reviewer/title/summarize）成本仍独立行；
- **消息级恢复合并**（`recover_messages`/`SessionJournal.merge_messages`）：恢复 =
  **快照 + WAL 尾 → `messages_log`**（映射经 `core.log.SessionLog`——与实时路径
  **同一实现**）；tool 半程合成 `interrupted` 结果并插到 `assistant(tool_calls)`
  之后（配对有效）；水位 `checkpoint["journal_seq"]`（不重复合并）；CLI `/resume`、
  `--task` 续接、服务面 `SessionRuntime.open` **同一恢复源**；WebUI 历史读同一
  `messages_log`（无需改动）。

### WebUI（启停 + 审批卡——U 2026-09-24）

- **优雅停止单一路径**（`WebUISession.request_stop`）：**Ctrl+C / SIGTERM**
  （Windows 含 SIGBREAK）+ **`POST /api/shutdown`**（本机令牌：body `token` 或
  `X-DeepArche-Token`；无/错 → 403）+ **CLI `--stop`**（读运行态文件 → 同一路径）；
  启动打印 **PID / 端口 / 停止方法**；运行态文件
  `<work_dir>/.deeparche/webui.json`（pid/port/url/token——`--stop` 与双实例提示
  共用，优雅停止自动清理）；同工作目录二次启动 → 可见提示（不阻断）；
- **审批卡失效态**：决策后 `.confirm.resolved`（`pointer-events:none` + 降透明 +
  `aria-disabled`）——**禁止"看起来可点"**；决策文案「**已选择 允许/拒绝/记住**」
  且状态同步**不覆盖**为 expired；
- 说明：WebUI 展示/交互修复 P1–P7 与 B1–B7 已含于 **0.20.1**（本版不重复计入）。

### 测试

- `test_session_journal` **10 项**（WAL 读写/半行/压实/恢复 · kill ≤1 单元 ·
  step 账 kill 后 Σ · cost_of 单源 · 回合级对账 · **W12b 合并/interrupted/同一恢复源**）；
  `test_webui` **26 项**（+U1 启停/U2·U3 契约）；全量双平台 **96/96**。

## 0.20.1（2026-09-24 发布——Forgejo 自托管）

**缓存纪元：无**。相对 0.20.0，**system 字节与工具面（14 个工具）逐项一致**
（机械核对：0.20.0 冻结源 vs 本版——system sha256 相同 `c36abacb…`、工具面哈希
全同 `af694071…`、逐工具无差异）。本版为 **WebUI 展示/交互修复**（P1–P7 +
B1–B7），不触碰系统提示词 / 工具 schema / 通道 C 配置语义——升级后 prompt cache
**不失效**。

**升级注意（0.20 → 0.20.1）**：纯展示/交互层修复；配置目录（`.deeparche`）与会话
文件**兼容保留**；默认安装依赖**不变**；桌面可选 extras 不变。

### WebUI 展示修复（P1–P7——实时/历史组件同源）

- **实时流与历史回放共用同一套组件构建器**（`addTextBlock`/`addReasoningBlock`/
  `addToolCard`/`renderToolResult`）：text 分条、工具卡独立成行（tool-head + 结果
  块）、确认卡独立——不再把多段塞进一个 assistant body；
- **`/new` 页内确认**：清屏**不跳事件游标**（`command_confirm` 事件可续收——
  此前有状态无 UI）；
- **主区标题跟会话名**（无名再降级 workspace/会话 id）；**`html[data-theme]`
  单点落位**（此前恒 null）；
- **轻量 Markdown**（先整体转义、后白名单转换：粗体 / 行内码 / 围栏块 / 圆点）；
- **命令输出独立行**（`.msg.command`——与助手正文可区分）；
- **模式钮标「当前 · 可切」**；会话按**日历日分组**（今天/昨天/更早，不再恒"今天"）。

### WebUI 交互稳定性（B1–B7——防死锁 / 状态真实）

- **确认卡事件 + 状态双路驱动**：刷新 / 清屏 / 切会话后按
  `/api/state.pending_confirm` 重建**可点卡片**——禁止「状态 1、界面 0」死锁；
  已决/超时 → 卡片标记失效（可见）；
- **待决确认时阻止**输入 / 命令 / `/new` / 切会话 + **可见提示**（不静默排队）；
- **回合末（`turn_end`/`done`）立即刷新状态**（turns/cost 不滞留旧值；回合进行中
  显式标注「成本于回合末记账」——0 值可解释）；
- **确认参数 JSON 显示**（`_args_display`——服务面确认卡不再显示 Python repr
  单引号）；**风险徽章随界面语言**（ToolDef `risk_level` 补齐 + `data-risk`
  重渲染）；命令行去叠字（角色「命令」+ 原文）。

### 测试

- `test_webui` **24 项**（+4：QA P1–P7 契约 / B1 未决确认状态契约 / B2 回合末成本 /
  B3·B4·B7 前端契约）；全量双平台 **95/95**。

## 0.20.0（2026-09-24 发布——Forgejo 自托管）

**缓存纪元（发布说明）**：相对 0.19.0，产品工具面变化 **一处（一次性）**——
**`feishu_notify__send` description/schema 变更**（新增 `open_id` 私聊目标 + `chat_id`
描述修订；工具数不变 = 14）。**其余 13 个工具字节稳定**；**system 字节无变更**。
（机械核对：0.19 发布源 `65c9b7d` vs 本版——system sha256 相同；工具面哈希
仅 `feishu_notify__send` 不同。）**SystemModelCall（S1 reviewer 迁入 / S2 title / S3
summarize）为系统侧模型调用（非工具）**——不进 ToolRegistry / `list_schemas`，
**无**工具 schema 变化；WebUI 体验修复 / 飞书入站 / InputQueue / 主题 / 桌面壳
均为运行期/展示层——**system/tools 零变化**。

**升级注意（0.19 → 0.20）**：升级后**首次请求**因 `feishu_notify__send` schema 变化可能
未命中旧 prompt cache（一次性，属预期）；配置目录（`.deeparche`）与会话文件
**兼容保留**（无破坏性变更）。**默认安装依赖不变**；桌面壳为**可选 extras**
（`pip install "deeparche[desktop]"`——不安装不影响 CLI/WebUI 默认面）。

### 平台（SystemModelCall 通道 C）

- **通道 C 落地 + reviewer 迁入**（S1，`d9a10ea`）：`product/orch/model_calls/`
  （Spec 契约 + **强制 JSON** 解析 + Service）——单次/无状态/独立成本行/**非工具**；
  真源 `[model_calls.reviewer]` + 兼容 `[approval.reviewer]`（冲突真源优先 +
  可见告警）；审批决策链零变化。
- **会话自动命名**（S2，`6aa6965`）：`[model_calls.title]` **默认开**——仅首条
  用户消息后**一次**（checkpoint 标记 + 名称存在判定）；失败保持会话 id/名；
  `/name` 手动命名永不被覆盖；写 `SessionStore.name`（CLI/WebUI/飞书列表同读）。
- **压缩摘要迁入通道 C**（S3，`4b86368`）：`SystemModelSummarizer`——摘要请求
  **只经** `invoke("summarize")`（强制 JSON；失败 → **机械折叠**现状兜底）；
  装配期服务单例（title/summarize 成本行同源）；遗留 `[prompts] summary_prompt`
  降为"额外要求"层（显式优先；模板缺 `{guidance}` 可见告警）；压缩阈值/成对
  compaction 事件/`<compaction-summary>` 注入格式零变化。

### 展示层（WebUI）

- **体验修复批**（`8b6a0f2`）：压缩展示门控（未真压缩不刷屏）+ 文案 i18n 强化
  （结构化 cost_info / risk·decision 词条）+ **会话恢复**（`/api/history` 与
  CLI resume 同源 + 侧栏/重载回放）+ 无参 `/resume` 显式拒绝。
- **`/new` 页内确认**（`3f2658c`）：命令内确认 → 页内确认卡（非 TTY 不静默吞掉；
  超时拒绝——安全默认）。

### 渠道（飞书）

- **`feishu_notify__send` 双目标**（`d367eb1`）：群 `chat_id` / **私聊 `open_id`** 互斥；
  优先级 显式 > `FEISHU_DEFAULT_CHAT_ID` > `FEISHU_USER_OPEN_ID`；webhook 模式
  拒私聊（显式报错）。**缓存纪元：description + schema（+open_id）一次**。

### 桌面（新——可选）

- **桌面壳 pywebview（Win 原型）**（F3，`5964eed`）：`python -m
  deeparche.product.desktop`——第四个展示层（CLI/WebUI/飞书/桌面），**零业务**
  （只消费 WebUI 服务面：回环 + 随机端口同进程起 WebUI，窗口指向该 URL；关窗
  收尾复用既有 close）。可选依赖 `pywebview`（extras `desktop`——**延迟导入**；
  缺依赖可见报错 + 安装指引，默认安装面不受影响）；PyInstaller 目录分发
  （`product/desktop/packaging/`）。**mac/Linux 未验证**。

## 0.19.0（2026-09-23 发布——Forgejo 自托管）

**缓存纪元（发布说明）**：相对 0.18.0，产品工具面变化 **三处（一次性）**——
① **+1 工具 `code_index`**（批3——index/query/status/reset）；② **+1 工具
`feishu_notify__send`**（D2——飞书出站通知）；③ **`feishu_notify__send` description/schema
变更**（D2′——App Bot 优先 + 新增 `chat_id` 参数）。此后 name/description/
parameters 字节稳定（描述来自包内 `tool.toml` 单源）。**system 字节无变更**；
WebUI / 飞书入站 / InputQueue / 主题 / basePath / i18n 均为运行期/展示层——
**system/tools 零变化**。

**升级注意（0.18 → 0.19）**：升级后**首次请求**因工具面前缀变化可能未命中旧
prompt cache（一次性，属预期）；配置目录（`.deeparche`）与会话文件**兼容保留**
（无破坏性变更）。

### 平台/产品结构

- **InputQueue**（批4 S1，`371e990`）：唯一业务输入入口（user_text/command/
  confirm/cancel 四类；FIFO + 单消费者 + 深度上限拒绝；控制消息即时派发；
  source 审计）+ `ProductRuntime` 接线（run/stream/confirm/cancel/submit）。
- **CLI 迁输入队列**（批5 S2，`41da426`）：REPL 输入/命令/审批/取消经队列——
  行为逐字保持（真实 CLI S1–S4 全绿）。
- **product.api 收束**（批1，`c120e03`）：服务面契约测试 + 私有引用清理。
- **审批 reviewer 决策器**（批2，`03365c4`）：`[approval.reviewer]`（默认零变化）。
- **code_index pack**（批3，`cb4814c`）：向量化代码索引壳（index/query/status/
  reset；Mock 全链路绿）。
- **统一清单包**（批 C1–C3，`9be9ff0`/`918a6a5`/`7dfe8ce`）：ManifestLoader
  （tool/agent 双迁入——字段契约 fail-visible）+ 统一发现（有序扫描根/覆盖/
  去重/REJECT 边界）+ ChannelRegistry（CLI 内置渠道；渠道模型可见化）。

### 展示层（WebUI——默认内置）

- **WebUI 最小会话面**（D1，`1d614bf`）：`python -m deeparche.product.webui`
  （本地回环；用户文本/命令/确认经 InputQueue `source=webui`；事件流游标拉取；
  确认独立请求——三键幂等 + 超时 deny）。
- **反代 basePath + i18n**（F2，`15c7df4`）：后缀匹配路由（前缀无关）+
  `window.__BASE__` 注入（探测顺序：显式配置 → 反代头 → URL 推断 → 回退）+
  zh-CN/en 词条 + 用户覆盖词条目录。
- **主题能力**（F1，`5a9917e`/`806e8d4`）：`theme.toml` 清单单源 + 内置/用户
  覆盖 + **亮暗声明门控**（未声明 → 不渲染切换钮）。
- **默认主题对齐 Codex Desktop**（F1-UI，`23a7159`/`76bfc8d`）：中性灰 token 层 +
  桌面骨架（顶栏/可折叠侧栏/工具 mono 头/确认焦点卡/composer）+ 主按钮对比回归
  （测试断言 ≥4.5）。

### 渠道（飞书）

- **出站通知 tools**（D2，`32c39fa`）：产品 pack `feishu_notify`（`feishu_notify__send`——
  自定义机器人 webhook；零泄漏/fail-visible）。
- **App Bot 出站修正**（D2′，`0b707e5`）：`product/feishu/` 单源（tenant token
  缓存/过期前刷新 + `im/v1/messages` + 群列表）；`feishu_notify__send` **App Bot 优先**
  （webhook 回退）+ 显式 `chat_id`（net 审批资源）；真实端点验收（token ✅）。
- **入站渠道**（D3，`e8f16b9`/`bfffe8b`/`c1ce7d8`/`79965c5`）：长连接协议
  （pbbp2 帧/ACK/保活/MiniWS——stdlib）+ `im.message.receive_v1` → InputQueue
  `source=feishu` → **一 chat 一会话** → 回流 `send_text`；确认文本应答
  （allow/deny/remember；超时 deny）；唯一入口
  `python -m deeparche.product.feishu.inbound`（真实 echo 已验证）。

## 0.18.0（2026-09-19 发布——Forgejo 自托管）

**缓存纪元（发布说明）**：本版产品工具面 **+1 工具（`workspace_scaffold`）**
——升级后首次会话的 tools schema 与 0.17 不同（一次性）；此后
name/description/parameters 字节稳定。system 字节无变更。

- 审计清单执行批（2026-09-17，`70df30e`）：R4-1 继承面守卫 / R1 尾巴连接键
  （`[providers.<id>].timeout|max_retries`）/ C2–C6 收敛 / P1 智能体账本迁
  components / P2 `ctx.work_dir` 单源 / P4 覆盖构建单点 / B·D 文档批。
- C2b（2026-09-18，`40ab503`）：sandbox 清理 returncode/stderr 可见性 +
  白名单（容器不存在静默）；WSL 真实 Docker 复验 5/5。
- R4-2（2026-09-18，`40e3a75`）：子代理构造收口 `SubAgentDeps` + `SubAgentPolicy`
  （frozen；嵌套 `dataclasses.replace` 只改差异——手抄漏传结构性免疫）。
- workspace_scaffold 工具包（2026-09-18，`7830812`）：产品 P2 packs 注册通道
  （`[tools] product_packs` 总闸 + 单包 enabled；`product/tools/packs/`）——
  **缓存纪元：产品工具面 +1 工具（description/schema 自此字节稳定）**。
- S2（2026-09-19）：F8 声明式后台取消——`ToolDef.cancel_factory` +
  `CancelSlot`（submit 时求值/contextvar 协作交换/`shell_execute` 进程组
  终止最小实现）；未声明工具行为不变；不进 tools schema。
- S1（2026-09-19）：`/model` × fallback 链语义收尾——整链重建
  （`providers.build_fallback_llm` 单源；`rebuild_llm` 就地重建链成员；切到备供应商去重）+
  操作后链状态提示行。
- 产品硬化批 A（2026-09-18，`8a17388`）：`[sandbox].failure` 与
  `[agent] fallback_providers` 显式接线（默认行为不变；单源注入）。
- S3（2026-09-19）：R4-3 `_drive` 拆分（纯搬移——行为逐字节保持；阶段方法 +
  `_DriveState`）。
- D2（2026-09-18）：版本历史迁本文件（`__version__` 单一来源不变）。

---

### 0.3.0（2026-08-19）：子代理架构 v3 全量（完整实例语义/管理工具集 7 件/
装配统一合集/配置消费链修复）——见 .tasks/DONE/子代理架构v3实施完成-20260819.md
### 0.3.1（2026-08-19 发行包测试暴露修复）：build_loop max_turns None 回退
（range(None) 崩溃）——见 .tmp/package-eval/t2_orch.py
### 0.3.2（2026-08-19 示例同步）：examples 更新至 0.3.x 语义（审批恒上浮/
独立记账/管理工具集/cost_presets 补传）——包内示例与版本一致
### 0.4.0（2026-09-12 三周批次）：权限最小语义重构/工具源独立化与热重载/
CommandDef 双通道/生产路线 v2（单源收敛+门面+极简执行器）/定价 v2
（条件覆盖+成本快照）/model_info 时段目录/DeepSeek 模型名更新/
测试隔离与 WSL 兼容修复/依赖补录（pillow/tomli/wcwidth）
### 0.5.0（2026-09-12 平台/产品分层）：平台零约定（core/llm/orch/builtin——
配置/审批/装配/工具/技能去约定，守卫全绿）；产品归 product/
（config/assembly/agents/actions/approval/checkpoint/revert/instructions/
tools/api/cli）；API 行为兼容（入口/配置格式/命令不变）——
见 .tasks/PLAN/平台产品分层重构-20260912.md
### 0.6.0（2026-09-12 底座卓越批次）：顶层惰性导出（平台可独立加载——core
导入不再连带产品与重依赖）/成本记账收进内核 usage_sink（漏调恒 0 根治）/
LLM 一级注入 BuildConfig.llm/SessionRuntime+run_agent_once（会话绑定与
恢复单源）/门面补齐（[tools] paths、会话目录随 work_dir、.env 与 CLI
共源）/provider ${ENV} 惰性解析（未选中不再炸）/定价 tokens-only（未配置
不折算金额）/warn 事件分级/性能基准基线/ProductRuntime 服务面（多前端——
CLI 不再是唯一展示层）/应用编排下沉 product/orch/app + CLI 拆薄
（main 2552→587 行）/第三方接入与扩展指南（docs/）+ 产品契约面守卫
### 0.6.1（2026-09-12 补丁——开发者模拟测试暴露）：ProductRuntime 接线
[hooks] paths 与 Skills（默认目录 + [skills] 追加 + skill_* 工具面）——
此前两者仅 CLI 消费，非 CLI 前端按文档配置静默不生效；并行工具调用
落盘合并为单条 assistant 消息（修复前每调用一条 → resume 重放 API 400
"insufficient tool messages following tool_calls"）+ 旧数据读取合并
### 0.6.2（2026-09-12 补丁——真实 CLI 交互测试暴露）：REPL 运行期缺失导入
修复（_strip_env_details/_cli_emit/_consume_stream/_detect_clipboard_image/
_maybe_hint_media_path/_print_separator/_reset_console_mode/print_help/
handle_transcript/resolve_model_config/interactive_select/revert 回调）；
CLI [tools] paths 路径缺失导入（app.local_config_path/find_user_config）；
pricing Any 导入；测试重复导入清理——静态 F821/F811 全仓清零
### 0.7.0（2026-09-13 契约收敛与开发者模拟批次）：product.orch.* 定级收敛
（模块整体内部——公共面=product/product.api 再导出集合；SESSIONS_DIR
定为会话数据契约公开；示例全部改走公共面 + "示例契约面"守卫）/
ProductRuntime 接线补齐（MCP 服务器启动、subagent 工具注册、预设发现
——此前服务面按文档配置静默不生效，s7 开发者模拟暴露）/扩展点指南
增补子代理与检查点回滚两节（稳定面）/examples 重写（quickstart_api
零内部导入 + 官方命令桥 + Mock 回退）——见 .tasks/PLAN/
### 0.7批次-契约收敛与开发者模拟-20260913.md
### 0.7.1（2026-09-13 补丁——会话 400 崩溃定位修复）：并行工具调用中媒体
合成 user 消息按**连续 tool 段延后**（此前插在响应之间——DeepSeek
"insufficient tool messages following tool_calls" 400，Blender 建模
会话实况复现）/ 新增发送前修复器 ensure_tool_pairing（批内插队后移/
孤立工具转 user/缺响应合成——幂等且可见）/ 裁剪与压缩组边界吸附
（截断不切工具批次）——见 .tasks/PLAN/会话400崩溃-定位与修复报告-20260913.md
### 0.7.2（2026-09-13 压缩单轨化——用户定稿）：真实 usage 为唯一决策源
（api_input 实计回写 + resume 种子 tokens_last；无实计不决策——不猜测）
/ 媒体回退权重固定 1024/块（对齐供应商文档上限——不再按 base64 长度
膨胀；此前 2MB 图估 50 万 tokens 导致频繁压缩）/ 子代理独立策略
（CompactionPolicy.clone——父子状态零共享）/ build_messages 默认不裁剪
（估算退出主路径——TruncationBudget 显式 opt-in）——见 .tasks/PLAN/
压缩单轨化设计-20260913.md
### 0.8.0（2026-09-13 审计修复批次——双轨/无背书回退清零）：
A1 估算 usage 守卫（Usage.is_real——决策链只信真实实计；估算仅展示 +
首次可见提示）/ B3 服务面沙箱同源（ProductRuntime 读 [sandbox].mode +
参数覆盖 + fail fast + 降级可见）/ A2 媒体估算按供应商（DeepSeek
≤1024 上限夹逼；MiMo patch 公式）/ A3 文本估算校准（CJK≈1/字、
ASCII≈4 字/token）/ B1 删除窗口魔术公式（未收录 = 0 + 可见告警）/
B2 模型选择精确匹配（删除模糊子串）/ A4 删除死配置 max_context_size /
B4 删除 legacy 配置目录兼容 / B5 子代理结果格式化单源下沉 core /
B6 数据表来源与日期标注 / B7 [tools] result_truncate_limit 入配置域
——见 .tasks/PLAN/审计-双轨与无背书回退-20260913.md（定位）与
审计修复批次-20260913.md（执行方案）
### 0.9.0（2026-09-13 路线 B——估算单路化与分层基线）：删除裁剪死通道
（TruncationBudget/ContextBudget/build_messages max_tokens——估算退出
一切决策，上下文只由真实 usage 压缩 + 厂商硬限管理）/ 估算单源
core/token_estimate.py（文本 + 折叠权重 + 媒体按供应商；llm/media
只留协议转换与门控）/ _fold_weight 定性（排序专用、非预算判定）/
服务面子代理审批 tick 同源接线（ProductRuntime——子代理内审批此前
无人 resolve、卡到 600s 超时拒绝的修复）——见 .tasks/PLAN/
估算单路化与分层基线-20260913.md
### 0.10.0（2026-09-13 路线 A——轮次不限与默认开放）：max_turns <= 0 =
不限制（全链统一：AgentLoop/BuildConfig/build_loop/CLI/runtime/
ProductRuntime/子代理链）；默认改为不限制（移除 30/20/100 封顶
——护栏 = doom-loop + 真实 usage 压缩 + 厂商硬限 + 取消/成本可见）/
/max-turns 0 接受；无上限模式每 100 轮 warn 级进度提示（不打断）/
[subagent] max_turns_max 默认 0（0=不限制工具参数）——见 .tasks/PLAN/
轮次不限与默认开放-20260913.md
### 0.10.1（2026-09-13 [subagent] 配额与等待默认开放——用户定稿）：
max_concurrent 默认 2→8（覆盖常见并行批量 2-8；软拒绝可恢复）/
max_total 默认 10→0（计数不回收——硬顶会在会话中途阻断工作流；
>0 时仍可作成本兜底）/ wait_timeout 默认 600→3600（回合收口误杀
合法长任务的修复——与 wait_timeout_ms 同 1 小时对齐；0=无限仍可）/
assembly 的 max_turns_max 死回退（100）清理
### 0.11.0（2026-09-13 工具默认与信息可见性——子任务 A–E）：
内核：结果截断默认 10000→20000（单源 DEFAULT_RESULT_TRUNCATE_CHARS；
### 0=禁用）；doom-loop 阈值开放配置（[agent] 域，0=禁用检测）；后台停滞
默认 600→3600（与 wait_timeout_ms 对齐）；MCP 工具调用超时拆分
tool_timeout（默认 300——握手仍 30）
builtin：统一落盘 output_store（store_preview——预览+路径引用；未配置
→ 可见截断）；工具默认值单源 limits.py；file_read 默认 500 行 +
分页页脚 + limit<=0=全部；file_grep/glob max_results（0=不限）+
超限跳过可见计数 + 行省略标记；webfetch timeout/max_bytes/max_chars
参数化（0=不限）；shell 默认 120s + 0=不限 + 私有落盘收敛；recall/
repo_map/skills/子代理管理工具页脚与 0=不限；minimal_subagent 0=不限
语义对齐
产品：[tools] output_dump_dir / result_truncate_limit / ToolLimits 单点
映射；shell_tmp_dir→tools_tmp_dir；LLM 超时权威修复（自定义不被回置）；
fps/120,3/截断/配额同源重复清理；死字段清理（connect_timeout/
SandboxRequest.timeout_seconds）
配置加载语义重设计（2026-09-13 用户批准）：会话配置单点解析/合并——
SessionConfig/SessionOverrides/resolve_session_config；优先级 显式 >
智能体预设 > toml 四层 > 域默认（装配为唯一合并点）；CLI 只做显式覆盖
（移除 flatten 与默认注入）；服务面消费配置 + session_overrides；DEFAULTS
脚手架 + 注释版配置清单；flatten_config 删除；预设级 MCP tool_timeout
补单；废弃死配置清理（max_context_size / [cost] 旧基价键 / mcp_* 字段）
修复：成本原地恢复全站扫尾——/resume、/new、--task 会话切换改
restore_from（内核 usage_sink 绑定实例；替换实例致恢复后记账丢失）
### 0.12.0（2026-09-14 九项标准全层审计修复——core/orch/产品）：
审计：四层只读审计 + 逐项复核（.tasks/PLAN/九项标准全层审计-20260914.md）
正确性：capability_guard 下 shell 必崩（run_command 缺 proc_registry）/
注入改写已发送 user 字节→未发送才折入+尾部追加（缓存铁律）/压缩摘要
extra 被转换层丢弃（回滚视图链断）→透传/子代理工具参数双重 JSON 编码
→dict 透传/快照失败中断回合落盘→降级告警/agent-new 写发现链外目录→
.deeparche/agents/门面 sandbox 默认覆盖配置→None 读配置/Ctrl+C 持
装配期 loop→调用期取值/_ACTIVE_SUBAGENT_MGR 时序/服务面 subagent_mgr
未接线与 close 不取消/弃流无收尾；摘要线程池泄漏/doom force 被 warn=0
短路/sandbox 0=不限不一致/后台 dict 结果解包
接线一致性（多前端接线漂移根治）：提示词基座单源（装配层 1.5——服务面
system 补齐 FRAMEWORK_PROMPT/TOOLS_DESCRIPTION/默认预设）；restore_llm_
settings 单源（/resume 与 --task 共用；--task 续接补齐消息规范化+
checkpoint 语义+模型/思考恢复）；/compact 摘要落盘单源；热重载刷新后
重建 loop 视图+失败可见+退出 stop；预设 skills 切出回收；system 重建
保留 persistent（ContextManager.clone_with_system）
清理与收口：[safety] 死链整体移除（BuildConfig 4 字段/AgentPreset.
default_level/装配传参/preset_to_toml 生成——旧文件加载仍告警）；常量
单源（ToolLimits.result_budget/TRUNCATE_SUFFIX/b64 回退估算）；ToolRegistry
构造单源（register/add 共用——H5/H7 漏参根治）；CLI main 死导入 ~60 项
清理；pycache/功能树/示例文档同步
破坏性变更：BuildConfig 与 AgentPreset 字段删除；注入消息形状调整
（尾部追加）；/agent-new 目录变更；--task 续接语义对齐 /resume
### 0.13.0（2026-09-14 遗留九项 + 崩溃回收）：
遗留九项（审计修复批次收尾）：
- 工具轮叙述落盘形状=实发（append_tool_call content / StreamSession.
last_round_content / done.content=末轮正文；README 契约同步）
- FileSessionStore meta 缓存（save 免全量回读；损坏文件不静默重置）
- resume 产品级单入口（product/orch/restore.py：build_restore_plan/
apply_llm_settings/apply_agent_identity——/resume、--task、服务面
restore_product_state 共用；SessionRuntime.open(on_loaded=) 平台钩子；
/resume 获得 subagent-kind 续接）
- 服务面审批审计（api/policy/error 三路径同 log_audit 单源）
- 成本展示单源 print_cost_line；completer 会话列表 TTL 缓存；
banner 与 /help 命令清单同源；renderer 公开接口
- 清理：approval.saved 死参链、_pending_usage/drain_usage 死码、
renderer.cost_summary 死方法；tool_families 行为守卫
崩溃回收（未送达内容回收——用户定调）：
- 送达边界（首事件=已送达）+ 未送达区载荷剥离 + 失败说明作为工具结果
交还模型 + 有界重发（内核默认 2；[agent] recycle_max_per_turn 可配；
### 0=禁用）；熔断结束本轮**不锁会话**
- 分类保守：仅"可判定未送达且端点拒绝受理"（4xx/413/422 或
body/limit/size 关键词）可回收；超时/5xx/流中断不回收（防误伤）
- TurnResult.abort_reason 与 cancelled（用户取消）**语义分离**；
内部事件 tool_result_rewrite（上下文与落盘同源——主/子代理共用）；
错误事件附 extra 分类字段（llm/client）
行为变更：done/TurnResult content 语义（末轮）；错误事件 extra 扩展；
新内部事件；[agent] 新增 recycle_max_per_turn；服务面默认行为不变
### 0.14.0（2026-09-15 交互健壮性与提醒输出 + Skills 口径）：
交互健壮性（用户实测修复）：
- Ctrl+C 语义统一：空闲/命令输出期**双击退出**（首次提示、2 秒内
二次退出；EOF/Ctrl+D 保持直接退出）；执行窗口控制台回调**强引用**
（防 GC 静默失效）+ 注册幂等 + 模式切换失败可见提示
- 回合级/命令级兜底：KeyboardInterrupt=保存+回输入态；异常=风格化
报错+保持——**异常终止不再带 traceback 退出**
- 交互回归 S4：流式中 Ctrl+C → 不退出 + 回输入态（纳入发行闸门）
提醒输出统一：warnings.formatwarning → 一行 DIM "[提示]"（去文件路径/
类名——修复"报错输出割裂"）；会话 meta 告警**误报修复**（0.13.0 回归：
缓存热不再误报"文件损坏"；仅缓存缺失+读取失败才告警）
崩溃回收提示策略 A（用户定稿）：**就地输出**（紧跟回收/重试时点，不
累计到回合末）；默认仅首次一行 ⟲；/display compact 静默、verbose 详细；
熔断/最终失败必输出（黄 + 恢复指引）
Skills 口径收紧：**只识别 SKILL.md**（对齐 docs/extending.md 约定；
其它 .md 作为资源经 skill_get 可见）；skill_list 描述名单上限
[tools] skill_name_list_max（默认 50；0=不限）
行为变更：空闲 Ctrl+C 一按不再退出；回合异常不再退出；技能发现数量
（只认 SKILL.md）；工具描述名单上限（防 tools 描述膨胀）
### 0.15.0（2026-09-15 默认智能体提示词与预设示例）：
- FRAMEWORK_PROMPT 重写为四节基座（安全模型 / 工作方法 / 工具使用通则 /
输出规范；≈2.1KB——提炼通用工程纪律：先调查后动手、最小改动、高风险
先确认、验证闭环、失败如实报告、复杂任务先分解）
- TOOLS_DESCRIPTION 补"工具结果行为"元认知（截断按页脚续读 / 超大结果
落盘按路径读取 / 后台占位符不轮询 / 回收说明=未送达需缩小参数重试）
- **缓存纪元声明**：基座提示词字节变更——各会话首次请求的 system 前缀
缓存重置一次（静态后恢复）；属预期行为
- 预设示例：docs/agent.example.toml（全字段注释）+ examples/product/
agents/reviewer/（可复制即用：agent.toml + system.md 示范）；
docs/extending.md 预设字段全集表与示例指针
- 夹具/文档纠偏：test_assembly 的 [prompt] 死键 → system.md 真机制+断言；
deeparche.example.toml 提示词注释同步
家族工具规模化与引导归位（A+B+C——同日补充定稿）：
- **引导归位 + 描述去数据化**：skill/mcp 工具描述=稳定契约（用途/时机/
出口——不含数量/名单/状态；数据经调用返回）；新增 mcp_changes /
skill_changes 变更查询；基座工作方法加"能力盘点（按需——简单问答
不盘点）"
- **分页（默认开放但可调）**：skill_list/skill_search/mcp_list/
mcp_changes/mcp_find 全部支持 top/offset + 计数头 + **续查页脚**
（页脚预算保底——防"一次查不完→反复走死路"）；默认页大小 0=不限
- **能力变更可见性（A5）**：家族按名称聚合变更表 + 启动快照对比
（<work_dir>/.deeparche/capabilities.snapshot.json——跨会话"自动知道
变了什么"）；回合边界 drain 双通道（用户提示 + 模型注入 + 落盘存档
——追加-only）；[tools] change_log_max（0=不限）
- **热重载简化**：签名只统计 SKILL.md；刷新只 discover（描述稳定→
不再重注册）；删除 SkillManager.refresh_tools
- **skills 规模化**：发现懒加载（只读头部 8KB 元数据——不驻留全文）；
检索名称命中加权；正文按 (name,mtime) 缓存
- **MCP lazy（opt-in）**：`[mcp] lazy_threshold=0`（默认禁用=始终全量
注册）；超阈值服务器工具不注册，mcp_find 检索并**激活**（与 eager
同一注册路径——权限/审批/落盘同源；无 mcp_call 第二入口）
- 配置：[tools] skill_name_list_max 默认 50→0（语义=默认页大小）、
mcp_list_page_size（0）、change_log_max（0）、mcp_lazy_threshold（0）
发行验证修复（2026-09-15——现场冒烟暴露，发行前并入本版）：
- **视图回填锚定 master**：`assembly._rebuild_view` 闭包变量此前被步骤 4
重绑为预设过滤视图——master 后注册工具（MCP lazy 激活/热重载）在
loop 视图静默缺失（自 0.12 热重载回填引入的潜伏缺陷；lazy 激活现场
冒烟暴露"激活后执行 not found"）；修复后热重载与激活端到端可用
- **服务面 MCP 配置透传**：ProductRuntime 装配补 `mcp_config`（此前与
CLI 接线漂移——[mcp] lazy_threshold 在服务面静默失效）
- deeparche.example.toml 补 `[mcp]` 表头（此前取消注释会落入上一张表）
### 0.17.0（2026-09-16 三方审计处置：接线统一 + 缺陷修复 + 结构收敛）：
- **U 接线统一**：①供应商解析单源 `resolve_active_provider`（CLI 薄包装
+ 服务面共用；坏成本预设统一 warnings 可见+降级；load_cost_presets
容器类型校验修复）②persistent 工具族收归 `register_product_tools`
单源（**服务面补齐**——此前仅 CLI 有）③审批审计单点
`audited_decision`（CLI 主线/子代理弹窗/服务面决策三调用面收口 +
防回潮源码守卫）
- **F 修复**：Fallback×LLMClient 建立期判定（首项 error 事件=建立失败
→切换——修复"真实失败路径永不切换"；全失败交付末位事件）；
hooks 文档对齐行为；adapter 默认值走 constants；CostTracker 默认
unpriced；context b64 单源；runtime_rules 解析失败 warnings 可见；
session id 加熵（uuid4）；has_running/has_active 合并；子代理六文件
死 import 清理（95 处——含恢复误删的公共再导出）；工具默认值单源
（ToolLimits +persistent/子代理三键）；文件工具原子写
（临时文件+os.replace——崩溃不产生半截文件）；删除 cli/prompts 壳
- **R 重构**：LLM 构造单源（bootstrap 经 `build_llm_client`；
BuildConfig +timeout/max_retries 可配）；**adapter 六路径 kwargs 公共
构建**（三构建器——12 路径请求 payload 前后快照逐字节一致）；
`UNSET` 哨兵公开化（产品私有导入收口）+ 删死代码 fmt；product
私有耦合公开化（`load_global_hooks`/`make_mcp_manager`/
`SkillManager.add_directory|remove_directories`）+ 防回潮守卫
- **X 显式化（文档）**：integration.md 能力边界（热重载/快照为自建
装配显式项）；extending.md 安全与路径策略（审批关闭=无边界警示）+
平台组件定位（FallbackLLM 未接入产品）；cwd≡work_dir 显式注释
- 测试：新增协议守卫（六路径请求面快照）/供应商解析/回退/默认值单源/
原子写/私有耦合守卫——双平台 74/74
### 0.16.0（2026-09-15 用户工具热重载真实性 + MCP 连接态专项）：
- **用户工具热重载签名覆盖包内源码**：签名从"只看 tool.toml"扩为
"tool.toml + 工具包内 *.py"（entry/辅助模块改动即触发——此前改
entry.py 不触发、须同时动 tool.toml）；加载器配套：重载前清理本包
模块缓存 + 同名顶层模块 + 本包 __pycache__（.pyc 校验键=源 mtime
秒+大小——**同秒同长度的快速编辑会命中陈旧字节码**）——"改了不
生效"假热重载根治；用户工具注册盖 scope="user" 归属戳记（热重载
按此注销——此前该注销条件**全仓无写入点**：改名/删除的工具残留
旧定义）
- **MCP 远程传输（Streamable HTTP）**：[[mcp.servers]] 支持
url=http(s) 端点（与 command **互斥且必居其一**——单源校验
build_mcp_server_config）；headers 支持 ${ENV}（启动点插值——复用
providers 插值实现；缺失变量显式报错、错误信息不回显值）；会话层
按传输分派（SDK streamable_http_client + 官方 http 客户端工厂——
自有 client 生命周期自理）
- **MCP 自动重连**：工具调用遇"明确连接态"异常（类型集 + 因果链遍历
+ SDK 合成措辞——保守分类，业务错误/超时/手动停止不触发）→ 后台
指数退避重连（1s×2^n 封顶 reconnect_backoff_max=60s——默认开）；
复用 stop+start 原语；手动 stop/restart/新 start 作废进行中的重连
（token——不复活已停止服务器）；状态在 mcp_list / /mcp 显示
"重连中：第 N 次；上次错误…"
- **拓扑回填收口（D0）**：start/stop/restart/重连成功统一回填 loop
视图（与 lazy 激活同一回调）——修复手动 /mcp restart 后视图残留
旧 ToolDef（旧关闭会话）的缺口
- 配置：[mcp] auto_reconnect（默认 true）/ reconnect_backoff_max（60）
- 文档：07_mcp.md 补传输矩阵与重连语义；12_用户工具扩展规范.md 补
热重载触发粒度；deeparche.example.toml 补 url/headers/重连示例
