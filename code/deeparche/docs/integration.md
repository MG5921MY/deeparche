# 第三方接入指南（ProductRuntime）

> 面向**非 CLI 前端**：WebUI / HTTP 服务 / 批处理 / 机器人 / 自动化流水线。
> CLI 只是产品的一个展示层；所有前端经同一服务面驱动产品。
> 公共契约分级见 [CONTRACT.md](../CONTRACT.md)；扩展方式见 [extending.md](extending.md)。

## 1. 安装与最小配置

```bash
# 从 PyPI 安装：
pip install deeparche

# 或从公开仓库源码安装：
# uv sync               # 创建 .venv 并按 uv.lock 安装依赖
# uv run deeparche      # 从源码启动 CLI
```

在工作目录准备配置（**两级来源·来源唯一**：本地级 `./.deeparche/` → 用户级
`~/.deeparche/`——首个“有配置”的层即工作区，读与写都只指向它；下例用本地级）：

```toml
# ./.deeparche/deeparche.toml（本地级——个人配置，不入库）
[agent]
provider = "deepseek"
model = "deepseek-v4.1-flash"

[providers.deepseek]
base_url = "https://api.deepseek.com"
api_key = "${DEEPSEEK_API_KEY}"     # 密钥只进 .env
protocol = "compatible"
models = ["deepseek-v4.1-flash"]
```

```bash
# ./.deeparche/.env（密钥；与 toml 同层——来源层 .env 优先于系统环境变量）
DEEPSEEK_API_KEY=sk-...
```

## 2. 快速开始（服务端）

```python
from deeparche.product.api import ProductRuntime

rt = ProductRuntime(
    work_dir="/srv/app",
    agent="code",              # 初始预设；未知名称直接 ValueError
    extra_dirs=["/srv/app/tools"],  # 产品工具源额外目录
)

# 同步回合：审批回调 = 你的策略；emit = 你的日志/SSE 通道
result = rt.run("分析当前目录结构",
                on_approval=lambda info: "approve",   # ApprovalInfo（身份+展示）
                emit=lambda text, level="info": logger.info("[%s] %s", level, text))
print(result.final_content)
print(rt.cost_summary())                          # "本轮 … | 累计 … | ¥…"

# 增量渲染：DisplayEvent 流（后台线程驱动——消费完本轮已落盘）
for ev in rt.stream("继续：给出优化建议"):
    if ev.type == "text":
        send_sse(ev.delta)
    elif ev.type == "tool_call":
        send_sse(f"\n[tool] {ev.tool_name}\n")

# 业务命令（与 CLI 同一注册表/同一实现；公开 attachment 契约）
att = rt.attach("controller")
try:
    rt.execute_command(att.attachment_id, "/sessions",
                       emit=lambda t, lv="info": print(t))
    rt.execute_command(att.attachment_id, "/max-turns 8")
finally:
    rt.detach(att.attachment_id)

# 配置读写（结构化 DTO；默认返回原始配置值；restore 未暴露）
print(rt.config_get("display.verbose"))
print(rt.config_set("display.verbose", True))
backups = rt.config_backups(limit=50)
if backups["items"]:
    rt.config_restore(backups["items"][0]["name"])

# 异步审批：结构化 pending + 作答（底层仍为 FileApprovalBus）
pending = rt.approval_pending()
if pending:
    rt.approval_decide(pending[0]["request_id"], "allow", agent_id="channel-x")

# 续接（多进程/多请求：用 session_id 恢复历史 + 成本）
sid = rt.session_id
rt.close()
rt2 = ProductRuntime(work_dir="/srv/app", session_id=sid)
rt2.run("接着上次继续")
rt2.close()
```

无头一行版：`run_agent_once(task, components=..., session_mgr=...)`（先装配，
再单轮驱动——见 `deeparche.orch.runtime`）。

**命令桥范围**（与 `CONTRACT.md`《服务面细则》单一权威——本处为摘要）：

- **业务命令 29 条**（`register_commands`；摘要——完整清单见
  `CONTRACT.md`）：`/agent` `/approval` `/auth` `/cancel`
  `/cd` `/checkpoint` `/checkpoints` `/cleanup` `/compact` `/config`
  `/cost` `/cost-display` `/decide` `/diff` `/help` `/max-turns`
  `/model` `/name` `/new` `/pending` `/provider` `/pwd` `/reload`
  `/sandbox` `/save` `/sessions`（含 resume/show/fork/revert）
  `/thinking` `/verbose` `/workspace`；
- **能力命令随工具族注册**：`/tools` `/notices` `/code_index` `/todo`
  `/skills` `/persistent` `/mcp` `/subagent-cancel` `/goal` `/feishu`；
  `/reload [tools|mcp]` 是全局 always-on 命令（无源返回 no sources；
  不随 `product:hot_reload` pack/policy 消失）；
- `/exit` `/quit` `/q` 为 **REPL 展示层专属**（不在注册表——服务面不提供）；
- `rt.execute_command(attachment_id, text)` 未命中返回 `False`（不做静默兜底）。

**服务面公开面清单**（方法/属性/事件/审批语义）以 `CONTRACT.md`
《服务面细则》为准——契约测试 `tests/test_api_contract.py` 逐条校验
（文档↔代码一致守卫）。

**输入队列（多前端共用会话——批4 2026-09-22）**：`ProductRuntime.run/stream`
的业务输入统一经**输入队列**（单会话 FIFO 串行；实现自包含——多端接入前提）：

- `rt.submit("user_text" | "command", payload, source="webui")` → 入队（返回
  `EnqueueResult`；`accepted=False` = 队列满被拒——可见 error，不静默丢弃）；
- `confirm` / `cancel` 为**控制消息**（即时派发——进行中回合的延续）；
- 消费：`run/stream` 自动消费；自定义前端用
  `rt.input_queue.process_until(item_id)`（单消费者串行）；
- 契约细节（类型/来源/策略/禁止项）见 `CONTRACT.md`《输入队列契约》；
- **前端示例（已归档，2026-10-01）**：WebUI 最小会话面曾作为"如何只经服务面
  接一个新前端"的完整样板（用户文本/业务命令/确认全部经 `InputQueue`，
  `source="webui"`；事件流 = `DisplayEvent` JSON 化 + 游标拉取；确认走独立
  请求、同 id 只受理一次）。**它已随展示层封存归档**（`code/archived/webui/`）
  ——DSH 宿主提供对话界面，不再自养第二套 WebUI；恢复步骤见
  `code/archived/webui/RESTORE.md`。**渠道身份 `source="webui"` 保留**
  （服务面入队标签，与展示层实现解耦）。
- **渠道模型**（批 C3 2026-09-22）：**CLI = 产品内置渠道**（预注册——
  `source="cli"`，不靠用户 toml）；可插拔渠道以
  `channel.toml` 声明（统一清单发现；运行时批 C4）——渠道 inbound 即
  `InputQueue.enqueue(..., source=<渠道 source>)`，outbound（展示）由渠道
  自实现；`ChannelRegistry` 注册/枚举/装配（`product/orch/channels.py`）。
- **CLI 同源**（批5 2026-09-22）：交互 REPL 的用户输入/业务命令/审批
  confirm/Ctrl+C 取消同样经本队列（`product/cli/queue_wiring.py`——
  handler 全部指向既有 CLI 路径；本地 UI 命令如 /clear /exit 保留在展示层，
  不入队；/help 已收编命令注册表（业务命令，经同一队列/服务面同源））。

## 3. 事件契约（DisplayEvent）

| type | 关键字段 | 语义 |
|---|---|---|
| `reasoning` / `reasoning_end` | `delta` | 思考增量 / 思考段结束 |
| `text` | `delta` | 正文增量（渲染主通道） |
| `tool_call` | `tool_name` / `tool_arguments` | 工具调用开始 |
| `tool_result` | `tool_name` / `tool_result` / `tool_status` / `error_code` / `elapsed` | 工具结果（含错误码与耗时） |
| `confirm_request` | 同上 + `reason` / `model_reason` | 审批请求（经 `on_approval` 决策） |
| `compaction` | `delta` = `start`/`end` | 上下文压缩成对事件 |
| `tool_result_rewrite` | `tool_call_id` / `delta` | 崩溃回收（2026-09-14）：未送达工具结果被改写为失败说明——展示层同步消息日志（用户提示由 `warn` 承载） |
| `done` | `content` / `usage` / `extra` | 回合完成（usage = 本轮累计；content = 末轮正文——工具轮叙述见 tool_call 条目） |
| `step_ready` | `step_id` / `step_index` / `assistant_event_id` / `turn_id` / `usage` | 单个**新** LLM step 就绪（assistant 事件 durable 后；usage 为该次调用，不是轮累计；`turn_id` = 终态 assistant event_id，中间/未终态为 None；无新 step 的终态/取消不发，结束/取消看 done；**不含 cost**——step 成本以产品层 `cost.steps`/`StepCostView` 为准，前端不自建价格） |
| `warn` | `delta` | 非致命提醒（如轮次预警） |
| `error` | `delta` | 回合错误 |

**step 成本（G1-G6 2026-12-13）**：`step_ready` 只是通知引用（`usage` 为
单次调用；不含 cost/pricing），且只在 assistant 事件带来**新 step** 时发出；
无新 step 的终态/取消不发（结束/取消由 `done` + `cost.steps` 表达，不复制
既有 step）。step 成本唯一真源是 `rt.cost_steps(...)` /
Harness `cost.steps(handle, ...)`（产品层 `product/orch/cost_view.py` 的同一
`StepCostView` 只读投影）。
中断时已完成 step 可查，未收到 done usage 的 step 不生成；前端收到
`step_ready` 后更新 token/context 并查询/刷新投影，不得自建价格表，
也不得对通知累加金额。

**cost.steps 查询边界（2026-12-13 / U3 2026-12-15）**：实时 step 用
`rt.cost_steps(event_id=...)` / `step_id="<event_id>:<step_index>"`
查询当前 Context 热窗口——只投影该 assistant 事件，不触发 EventLog 全量
重建（`page.source="hot_context"`）；event 不在热窗口时返回 `items=()` +
`page.diagnostics[{kind: "not_in_hot_context"}]`，不自动全量扫描。历史/resume
仍用 `turn_id`/无 event 参数的事件页（`page.source="history"`），U3 起按事件
分页增量读取，不构造全量事件列表；返回公开冻结
`PageResult[TurnCostInfo, CostPageMeta]`（`items` 为 step 行 DTO）。
回合结束对账直接使用 `done.cost.entries`
（当前轮 step entries），不要调用 `cost.steps(turn_id)` 重复全量投影。

**cost.report / cost.turns（U3 2026-12-15）**：`cost.report(handle, *,
include_turn_rows=False, verify=False) -> CostReportInfo` 默认读取派生成本
账本/摘要（不调用 `_full_cost_events`/`_full_events`），`include_turn_rows=True`
只返回有界 turn rows（游标在 `turn_rows_next_before_turn_id`）；`verify=True`
显式重放完整事件校验并以事件为真源（不一致写 `cost_data_mismatch` diagnostics，
`partial=True`）。`cost.turns(handle, *, limit=50, before_turn_id=None,
owner="main") -> PageResult[TurnCostInfo, CostPageMeta]` 按派生账本轮次
游标分页，无重复/漏项。

消费方式两种：`rt.run(on_event=回调)`（推）或 `rt.stream()` 迭代（拉）。
审批回调 `on_approval(info: ApprovalInfo)` 返回值：`"approve"` / `"deny"` /
`"remember"`（非法值视同拒绝；缺省 `on_approval=None` → 安全拒绝——**非交互
环境不会静默放行**）。`ApprovalInfo` 字段：`request_id` / `session_id` /
`call_id` / `args_hash` / `source`（身份，来自确认事件/loop ticket）+
`tool_name` / `args_display` / `risk_line` / `model_reason` / `system_reason` /
`status`（展示，实时确认 `requested`）。身份必须用身份字段，不得解析展示
字符串；`source` 为空表示主代理。

## 4. 自定义前端要素

- **反馈通道**：`emit(text, level)` —— level ∈ `ok/warn/err/dim/info`（自定义
  前端自行映射颜色/日志/SSE）。
- **确认弹窗**：命令动作（如 `/sessions revert`、`/sessions delete`、`/new`）经
  `command_context(confirm=...)` 注入；缺省恒拒绝（安全默认）。
  这是**命令确认原语**的展示实现。CLI 侧（`_confirm_yn`）已接入**展示方选档**
  （与工具审批同一套）：`auto`（TTY⇒本地面板 / 非 TTY⇒**跨进程总线**——经
  `/pending` + `/decide` 由外部主体作答）、`local`（非 TTY ⇒ 可见拒绝）、`bus`。
  超时口径与工具审批**单源**（`DACH_APPROVAL_TIMEOUT_S`；缺省无限等）。
  自建前端可自持 `confirm`（如上），也可复用总线把命令确认交给外部主体。
- **选择器**：`command_context(select=...)`（如 `/provider` 无参时）。
- **历史渲染**：`command_context(render_history=...)`；服务面自行分页时用
  `rt.session_snapshot()` 的尾页 + `rt.history_page(cursor=before_cursor)`
  迭代旧页。`rt.messages_log` 只是当前展示缓存，不是完整历史。Snapshot
  没有版本字段；旧格式不提供解析/回退。
- **完整展示记录**：Snapshot/`history_page`/`session.show` 的记录返回完整
  语义字段（文本、工具参数/输出、compaction summary 等不裁切）；大
  `media_base64` 不内联，part 上以 `media_ref`（`event_id`/`part_index`/
  `media_type`/`mime_type`/`retrieval="event.detail"`）表示；http(s)
  `media_url` 原样保留。完整原始事件用
  `event.detail(handle, *, event_id)`（`rt.event_detail`）按 event_id 单源
  读取；`event.since` / `event.stream` 仍是完整原始 payload。
  展示页以**完整 InteractionUnit** 为单位：`limit` = unit 数（默认 20，
  范围 1..100）；单 unit 无论多大都完整返回；没有 8 MiB/max_bytes 字节
  预算。候选超 limit 留在下一页；cursor 只落完整 unit 边界。tail/before
  页 `before_cursor` 是最旧选中完整 unit 的 start_seq，下一次
  `before(before_cursor)` 会进入候选 unit（候选更旧）；after 页
  `after_cursor` 是最新选中完整 unit 的 end_seq，下一次
  `after(after_cursor)` 会进入候选 unit（候选更新）；after 页 `has_more`
  仍表示仍有更旧历史，不是有更新候选。
- **展示分页 scope**：`[display].event_page_size` / `event_page_cache_pages`
  只控制 `ProductRuntime` 的内部事件扫描页大小/缓存页数，不是响应预算；
  响应页按 InteractionUnit 数选择。只作用于
  Snapshot/history_page/session.show/TranscriptWindow；
  `FileSessionStore.load_window()
  .transcript` 是 orch 内部中性窗口，不是公共完整历史，也不读取 display
  配置；子代理 tail 同理。完整展示历史只走 Snapshot + `history_page`。
- **命令展示 scope**：`[display.commands]` 是产品展示投影（Snapshot/
  history_page/CLI replay/live 命令屏幕输出）。EventLog/audit/export 完整；
  展示端只渲染产品数据，不解析 default/overrides。
- **工作目录锚定**：`ProductRuntime(work_dir=...)`——配置发现 / 会话落盘 /
  快照全部以此为基准（服务多租户：每请求一个 work_dir 或每租户一个实例）。

## 5. 服务端清单（建议）

1. 每请求/每会话构造 `ProductRuntime`（轻量——装配为纯内存操作）；
2. `on_approval` 接你的审批系统（超时→`"deny"`——安全默认）；
3. `emit`/`on_event` 接 SSE/WebSocket/日志；
4. 会话持久化用默认文件存储或注入自定义 `SessionStore`（协议实现；
   必须提供 `open_journal()` → `EventJournalPort`；product/第三方不得
   直接 import/构造 concrete `EventJournal`）；
5. `close()` 幂等收尾：子代理/MCP/常驻进程 → 会话可写 writer journal →
   只读 display journal → SessionStore；释放后 `session.db` 不再被本进程占用。

完整可运行示例：`examples/dev/product/quickstart_headless.py`（零 CLI 依赖）。

### 关闭与删除会话（Windows）

```python
rt.close()                          # 或 service.session.close(handle)
service.session.delete(session_ref) # 会话已关闭/未运行
```

- 删除前必须先关闭对应 runtime / handle：`session.delete` 对仍被 Host 打开
  的会话返回 `session_busy`。关闭顺序是 writer journal → display journal →
  SessionStore；Windows 上 `session.db` 由打开态的 SQLite 连接持有，未关闭
  就删除会得到 `busy`（WinError 32）。
- 存储删除失败不静默：`SqliteSessionStore.delete` 返回 `False` 并以
  `RuntimeWarning` 给出 `busy` / `missing` / `io-error` 理由（含 session id）；
  `session.delete` 把 `False` 映射为 `HarnessError("session_delete_failed")`。
  目录被占用时保留，不谎报成功；关闭后可重试。
- 下游 WebUI/宿主应展示删除失败并在 `session.close` 后重试；
  `_close_state` 静默吞错或仅做 UI 重试属于下游加固，不是根因修复——
  根因是 writer journal 生命周期（上游已收口）。

## 6. 能力边界（自建装配的显式项——X1 2026-09-16）

服务面**不是 CLI 的镜像**：以下能力在 CLI 由展示层自动接线；自建前端
（ProductRuntime / 自装配）需**显式启用**（未启用时对应配置开关不生效——
是文档化边界，不是故障）：

| 能力 | CLI | 服务面（自建装配） |
|---|---|---|
| 热重载（`[tools] hot_reload*`） | 装配总是创建管理器；源 = `tools` / `mcp`（`tools` 聚合用户 / 当前 active agent / 渠道工具根；`mcp` 聚合全局 / 当前 active agent） | 同源（`ProductRuntime` / `assemble_session` 走同一装配）；`ProductRuntime(extra_dirs=[...])` 追加产品工具源目录；skills 独立懒刷新，hooks 不自动热重载 |
| 能力变更通知（A5：技能/MCP 变更） | 启动 `capabilities.startup_sync` + 回合边界 drain（打印+注入+落盘） | 启动调 `startup_sync(work_dir, skill_manager, mcp_manager)`；回合边界取 `take_notices(...)` 自行投递（或直接消费 `skill_changes` / `mcp_changes` 工具拉取） |
| 审批审计 | 决策点自动落盘 | **已内置**：服务面决策经 `audited_decision` 单点落盘（含 `on_approval=None` 的 policy 拒绝） |
| persistent 工具族 | 自动注册 | **已内置**（2026-09-16 U2 与 CLI 同源注册） |
| 文件工具边界 | 审批链 + `path_args` | 同源（审批关闭时无工作区边界——见 extending.md 安全与路径策略） |

## 7. 渠道/宿主（`product.harness`——唯一渠道公共 PyAPI）

服务面嵌入（上文）用 `ProductRuntime`；**渠道/宿主控制器**只依赖
`deeparche.product.harness`（不直接依赖 `ProductRuntime` / `CommandContext` /
内部 `product.orch`）：

```python
from deeparche.product.harness import HarnessService, SessionRef

service = HarnessService("/srv/app")
handle = service.session.create()          # 或 open/resume(SessionRef)
try:
    result = service.turn.run(handle, "你好", on_event=render_event)
    service.command.execute(handle, "/sessions", emit=log)
finally:
    service.session.close(handle)          # 释放 writer lease
```

- `session.create` 只建内存 pending（首次 turn 才物化）；`session.open` 不应用
  产品恢复语义，`session.resume` 应用 checkpoint 配置快照；`restore_info`
  可只读诊断恢复来源（`checkpoint` / `fallback` / `none`）。
- `turn.stream` / `turn.drive` / `turn.run` 同会话单 driver——第二个 driver
  显式 `HarnessError("turn_busy")`；渠道不自建第二 queue/审批/事件总线。
- 渠道工具（`channel.toml [channel].tools`）的解析/安装/卸载归
  `product.process`（经 runtime_factory/宿主装配落地），`harness` 只消费已
  初始化 runtime。
- **只读会话视图（Layer A durable / Layer B live observer）**：
  `handle = service.session.read(SessionRef(...))`
  - Host 未打开该会话 runtime：返回 Layer A durable `SessionReadHandle`
    （`mode="read_only"`、`live=False`、`runtime_attached=False`，无
    lease/attachment，不是 `SessionHandle`）。无需/不会打开 runtime 或加载
    工具与模型，`service.session.state(handle).runtime is None`；仅支持
    `service.session.state(handle)`、`service.session.show(handle, ...)` 与
    `service.event.snapshot/history/since/detail(handle)`；与现有展示
    投影/事件端口同源（展示记录为完整 unit，大 media 以 `media_ref` 表示，
    原始完整 payload 走 `event.detail`；`event.since/detail` 保留完整
    payload）。
  - **能力矩阵**：durable（`live=False`）对 runtime-only 读（`startup/
    capabilities`、`turn.status`、`queue.get/list/list_items`、`approval.list/
    get`、`config.source/get/list/sections/keys/backups`、`cost.summary/full/
    report/turns/steps`、`input.storage`、`input_history.list`、`attachment.get`、
    `event.targets/stream`、`command.candidates`、`session.restore_info/
    branch_info`、controller-only 的 `turn.user_activity/boundary`）统一返回
    `HarnessError("read_only_live_unavailable")`（details 含 `method` / `live` /
    `runtime_attached`，不伪造 queue/in_flight/approvals/空对象）；mutation
    统一 `read_only`；`session.get(read_handle)` 为 `read_only_unsupported`；
    `session.close(read_handle)` durable 为 `read_only`；不支持的
    `attachment.list/storage/cleanup` 为 `unsupported_capability`。
    Host 已打开该会话 runtime（含同进程已注册的子代理 session）：返回
    Layer B live `SessionReadHandle`（`live=True`、`runtime_attached=True`）
    并复用现有 `Attachment.role="observer"`（无 writer lease/controller，
    不新增工具/模型/runtime 装配）。支持上述 durable 方法与能力矩阵中的
    只读 API（按 observer 权限）；mutation/controller-only 统一 `read_only`
    拒绝；`service.session.close(read_handle)` 只释放自身 observer
    attachment，不影响 writer/runtime；底层 attachment 若不再为 observer
    （如 controller 转移）读取 fail-closed `permission_denied`。未注册/
    跨进程会话仍返回 durable `live=False`。
  - 跨进程与错误边界：SQLite 后端经 WAL 只读连接（`mode=ro`）读取已提交事务
    （writer 活跃/未提交不阻塞、不可见；提交后可增量轮询；writer 崩溃遗留的
    未提交 WAL 帧不可见；不持/不抢 lease；缺失 meta 缓存不重建）。File 后端
    只读且不写盘，依赖已有 `events.jsonl.index`（缺失/损坏 fail-visible，不
    自动重建），不承诺跨进程实时快照一致。每次读取按需打开/关闭只读 journal，
    reader 无跨调用状态；调用方保留返回的 `next_cursor`/`before_cursor`，在
    读取异常（`session_corrupt`）或重连（新 `HarnessService` / 新 read handle）
    后即可无重无漏续读。非法 `limit`/cursor（bool/float/字符串/负数）统一
    `invalid_argument`；不新增 activity persistence/schema、Host daemon/IPC、
    第二 runtime 或第二真源。
  - 子代理示例（按 child id 读取；parent/child 各自 writer lease 不受读取
    影响）：

    ```python
    from deeparche.product.harness import HarnessService, SessionReadHandle, SessionRef

    service = HarnessService(work)
    child = service.session.read(SessionRef(work, child_session_id, 0))
    assert isinstance(child, SessionReadHandle)
    state = service.session.state(child)
    assert state.info.agent_kind == "subagent"
    assert state.info.parent_session_id == parent_session_id
    cursor = service.event.since(child, 0, limit=500).next_cursor
    delta = service.event.since(child, cursor, limit=500)
    ```

  - CLI `/sessions show` 与 `--session` 预检继续使用同一 durable 只读服务；
    下游 WebUI 自行适配，不在本仓库做兼容。

### 工具状态只读访问（`service.state`）

WebUI/渠道要展示工具自持状态（如 todo/memory）时，用 `service.state`，不要与
`service.session.state` 混淆：后者是会话运行态/索引投影，前者只读
`<sessions>/<sid>/.state/` 的工具 JSON。

```python
from deeparche.product.harness import HarnessService, SessionRef

service = HarnessService(work_dir)
reader = service.session.read(SessionRef(work_dir, session_id, 0))

page = service.state.list(reader)           # MetadataView（元数据）
todo = service.state.read(reader, "todo")   # StateRecord（完整 data）

with service.state.watch(reader) as watch:  # 首项 snapshot，随后 updated/deleted
    for change in watch:
        if change.kind == "updated":
            # 事件不含 data；按 change.namespace 自行 read 最新完整记录
            current = service.state.read(reader, change.namespace)
```

- 只读：没有 `write`/`delete`；工具写语义归工具自己。`list`/`watch` 只给
  元数据（`data=None`），`read` 才返回完整 data；`revision` 是文件字节 sha256。
- 会话入口：`SessionReadHandle`（durable/live observer）或经 catalog 校验的
  `SessionRef`；不接受裸 session_id/任意路径。`list`/`read`/`watch` 共用同一
  校验：live handle 复用 observer attachment/runtime generation 校验，
  closed/伪造/attachment 失效/generation 变化按 `read_only_live_unavailable`/
  `attachment_not_found`/`stale_generation`/`permission_denied` fail-visible；
  不打开 runtime/lease、不增加 attachment、不要求 writer 在线。
- watch 绑定创建时的 handle/ref 生命周期：handle close、generation 变化、
  session 删除/移动 ⇒ 该订阅下一次轮询收到可见错误并停止；不自动 rebind，
  兄弟订阅/其他会话继续；调用方须重新 `list`/`read` 建快照后显式重新订阅。
- `read` 是调用时刻的最新记录（`revision` 是文件字节 sha256，只作变更/去重
  坐标），不是 `snapshot@revision` 的历史读取；没有按旧 revision 回读。
- watch 按 namespace 合并中间写（只保留最新待发 revision，不保证逐条迁移
  可见），无 replay/cursor：断线/重连/重启必须重新 `list`/`read` 建快照后
  再订阅；watch 不替代 EventLog，也不形成第二内容源。
- watch 不写 EventLog、不产生模型事件、不自动推送 UI：变更检测由**进程级
  共享 `StateWatchHub`** 提供——每进程一个轮询线程（不是每订阅一个），每
  tick 每个有订阅的会话只 scan 一次；订阅 key 是 canonical 会话 `.state/`
  目录 + namespace filter（`work_dir` 不是 key）；同进程多个
  `HarnessService` 共享，同 `work_dir` 的多进程各自独立 Hub、只经文件系统
  感知变化。每订阅独立 baseline；首项 metadata-only `snapshot`，随后
  `updated`/`deleted`；同 revision 去重、快速写合并；`close()` 只退订，
  无订阅者停止轮询。默认 `poll_interval_s=0.5`；进程级保护线
  `max_subscriptions=8192` / `max_sessions=1024`；`[state_watch]` 只读用户级
  `~/.deeparche/deeparche.toml`（`work_dir` 本地同名节不生效）。
- 单 Hub 线程每 tick 逐会话串行 scan：一个慢会话会推迟后续会话的本次 tick，
  不是跨会话并行隔离。`watch.next(timeout)` 同步阻塞，异步 WebUI 需自建
  线程/队列适配；SSE/多标签广播/面板生命周期由 WebUI 负责，上游不提供
  渠道/传输协议、不自动推送。
- 错误：缺会话 `session_not_found`、缺状态 `state_not_found`、损坏/非信封
  `state_corrupt`、非法参数/namespace `invalid_argument`；错误不回传路径。

完整最小示例：`examples/dev/product/quickstart_harness.py`；契约细则见
CONTRACT.md §产品·harness。
