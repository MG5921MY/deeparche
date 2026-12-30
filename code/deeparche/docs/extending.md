# 扩展点指南（DeepArche）

> 产品层提供的扩展面：工具包 / hooks / 智能体预设 / 权限 / 命令 / Skills /
> MCP / 子代理 / 检查点与回滚 / LLM 注入。每项标注稳定级别；分级定义见
> [CONTRACT.md](../CONTRACT.md)。
> 第三方接入（服务/前端）见 [integration.md](integration.md)。

## 1. 工具包（稳定——`[tools] paths`）

**角色速览**：

| 角色 | 位置 | 说明 |
|---|---|---|
| 产品工具管理器/注册器 | `product/tools/registry.py` | 产品内部管理器；不是工具本身 |
| 产品内置工具包 | `product/tools/packs/` | 真正的产品工具；固定命名空间、产品绑定更深、可做整合适配 |
| 用户工具包 | 工作区 `[tools] paths` | 产品外部工具；与 packs 同一 `tool.toml` + `entry.py:register` 契约 |
| 平台工具管理器/通用工具 | `builtin/registry.py` + `builtin/*` | 无 `.deeparche` 约定的平台面 |

产品内置包与用户工具包**同契约**；区别是前者产品内置、固定命名空间、产品绑定
更深、可做整合适配。产品适配不得削减现有能力，也不得限制未来工具。

在工作目录下放一个工具包目录，入口文件实现
`register(registry, *, work_dir, tools_config=None)`（`work_dir` = 装配期工作目录——
W0-1 2026-10-06 统一契约，见协议规范 12 第 4 节）：

```
tools/now_local/
├── tool.toml        # name / description / entry = "entry.py:register"
└── entry.py
```

**工具包的代码级约定**（装载器 `product/orch/tools_loader.py` 的**实际行为**——
文档与代码不一致时以代码为准，本清单由 `tests/test_extend_contract_doc.py` 机械看守）：

1. **`tool.toml` 键**：`name`（namespace；缺省 = 目录名；**声明了但非法**
   （非字符串/空白）→ 失败，不静默回退）、`prefix`（布尔，默认 `false`：
   `tools` 为最终 flat 名；`true`：`tools` 为 local 名，最终 `namespace__local`）、
   `tools`（不得为空；实际注册名必须一致）、`commands`（本包命令列表，可空）、
   `config_requires`（scoped 额外子表，可空）、`description`（缺省 `""`；
   **缓存红线**：不写版本号/动态数量）、
   `entry`（值 = `"路径.py:函数名"`，相对清单目录；`kind=tool` **必填**）、`enabled`（缺省 `true`；
   `false` = 跳过；非布尔 → 失败）。校验**单源**在 `product/manifest/loader.py::load_manifest`
   ⇒ 坏 TOML / 缺 entry / 非法 name 一律**可见报错**（不静默跳过）。
   `name` 是否必须等于目录名由**调用方策略**决定（`name_must_equal_dir`）：
   **产品内置包要求一致**（`product/tools/packs/*`），**用户工具包允许不一致**（拷贝即用）。
2. **entry 按文件路径加载**（`importlib` + `spec_from_file_location`），**不是**按包导入
   ⇒ **不要放 `__init__.py`**（对本通道无意义）。
3. **包内辅助模块用裸名导入**：加载窗口会把**包目录临时插入 `sys.path` 头部**
   （`sys.path.insert(0, pkg_dir)`，加载完成后移除）⇒ 同目录 `helpers.py` 用 `import helpers`
   引用即可（不要写 `from . import helpers`）。
4. **命名禁忌**：包内 `*.py` 的文件名**不要与标准库或常见顶层模块同名**
   （`cmd.py` / `types.py` / `json.py` / `helpers.py` …）——加载窗口内包目录优先，
   会**遮蔽**同名模块；这些同名顶层模块还会被热重载的模块缓存清理波及。
5. **`work_dir` 在注册期捕获**：工具 `fn` 只能收到模型参数（`core/tools.py` 是唯一调用入口）
   ⇒ 需要工作目录基准的工具必须在 `register(...)` 里捕获 `work_dir`
   （= 装配期工作目录，与内置工具族 `register_generic_tools(registry, work_dir, ...)` 同源同义）。
6. **静态装配期注册（缓存红线）**：工具面在装配期一次性注册、会话内**字节稳定**——
   **运行期动态注册禁止**（生效时机见 §1.1）。

```python
# entry.py —— registry.add 契约：name/description/parameters/fn（+read_only 等安全元数据）
# work_dir = 装配期工作目录（需要工作目录基准的工具在**注册期**捕获它——
# 工具 fn 只能收到模型参数；不用时可忽略，签名保留）
def register(registry, *, work_dir, tools_config=None):
    def now_local() -> str:
        import time
        return time.strftime("%Y-%m-%d %H:%M:%S")
    registry.add(
        name="now_local",
        description="返回本机当前时间",
        parameters={"type": "object", "properties": {}},
        fn=now_local,
        read_only=True,
    )
```

```toml
# deeparche.toml —— 声明加载（CLI 与 Agent/ProductRuntime 同一接线）
[tools]
paths = ["tools/now_local/tool.toml"]
```

可选：`[tools.file]` 还支持 `skip_dirs` / `ignore_files`（文件工具过滤）、
`[tools.persistent] max_tokens` 等（见 `deeparche.example.toml`）。
带安全元数据（`writes_local` / `network_access` / `executes_code`）的工具会
参与权限展示与审批风险行。

**文件文本编码策略（`[tools.file] text_encodings`——单源）**：`text_encodings`
是**文件文本读取策略的唯一配置源**（不是 `read`/`write`/`edit`/`grep`/`glob`
工具私有）：`file_tools`
（read/grep/edit 等）、`repo_map`、`skills`、`code_index`、`instructions`、
`checkpoint` 共享同一策略。`builtin/file_io.py` 是唯一编码真源
（BOM → binary → UTF-8 → 显式声明的 fallbacks；`binary` / `unknown_encoding`
可见），**builtin 不读 TOML**——由 product 解析后显式注入。默认只认
UTF-8/BOM；非 UTF-8 必须显式声明，不读 locale、不自动猜；不得用
`errors="replace"` 静默降级。不要在 `[tools.code_index]` 等工具节复制
`text_encodings`；唯一示例见 `deeparche.example.toml` 的 `[tools.file]`。

**配置写入纪律（2026-11-05）**：

- 新增配置写路径必须走 `product/orch/config_write.py`、
  `ConfigManager`（env-ref 写用 `ConfigManager.set_env_ref`）或
  `env.write_env_text` / `env.write_env_value`；不得在展示层/工具内直接
  `write_text` / `write_bytes` / `open(..., "w"/"a")` 写 `deeparche.toml`、
  `permissions.toml`、`.env` 或 `agent.toml`；
- 改已有配置前必须 `ConfigManager.backup()`；新建 `.env` / `deeparche.toml`
  为 `0600`，`permissions.toml` 为 `0644`，已有文件 preserve；
- **auth section writer 例外**：auth 写入 `[providers.<id>]` 是多键节追加，
  必须保留手工注释/未知键 ⇒ 使用整段 section writer，而不是
  `ConfigManager.set` 键级改写；仍必须 `ConfigManager.backup/load` +
  `atomic_write_text` + readback；
- POSIX `config_backup/` 目录 `0700`，备份文件继承源 mode；Windows 只做
  best-effort，不承诺 ACL；
- `product/orch/webui_prefs.py` 已随 archived WebUI 移至
  `code/archived/webui/webui_prefs.py`；active 代码不得导入或复制该模块；
  已有 `[webui]` 用户配置保持惰性，不迁移、不删除；
- 未来渠道/展示私有文件 `.deeparche/channels/feishu.toml`、
  `.deeparche/display/feishu.toml` 当前不创建；如新增，必须沿用同一入口；
- 源码守卫会识别 `config_write_target` / `ConfigManager` /
  `atomic_write_text` / `upsert_toml_keys` / `write_env_text` 写者符号；
  未审阅候选的输出是 `[FACT]` / `[CANDIDATE]` / `[ALLOWED]` 分诊，
  真实树出现未审阅候选时交审阅者裁定，不自动修改或扩 allowlist。

**发布前人工演练（提醒，不设 CI 门）**：真实 TTY 的 `getpass` / Ctrl+C / EOF；
真实 `~/.deeparche`；Windows ACL/权限行为。用户决策为主，不阻塞职责归位。

**后台工具与取消（F8/S2 2026-09-19——声明式可取消）**：
- 工具声明 `background=True`（或 `[tools] default_async`）→ 主循环经
  BackgroundRunner 异步执行；
- **声明可取消**：工具注册时给 `cancel_factory`（`registry.add(...,
  cancel_factory=fn)`——fn 收本次调用参数字典，返回 `CancelSlot`）。主循环
  在 **submit 时**求值该工厂，槽作级联回调（Ctrl+C/`cancel_all`/停滞超时时
  触发）。执行期**协作交换**：工具实现启动资源后
  `get_active_cancel_slot()` 取槽并 `slot.bind(终止器)`——内核经
  `bind_cancel_slot` 包装调用（**不改工具 fn 签名**）；返回/异常自动 unbind
  （取消变幂等 no-op）；
- **未声明**的工具：后台不保证协作取消（与先前一致——取消多为软标记，
  线程可能跑完）。两条语义与同步路径 `cancel_check` **并存，不合并**；
- 内置范例：`shell_execute` 已声明进程组终止（Windows `taskkill /T` 树杀；
  POSIX `killpg` 独立进程组）；自定义工具的最小写法见协议规范 12 §8；
- `cancel_factory`/`CancelSlot` **不进** tools JSON（`list_schemas` 只读
  name/description/parameters——缓存红线安全）。

**产品内建工具包（packs——2026-09-18）**：`product/tools/packs/<名>/tool.toml`
（固定命名空间——产品资产，与你工作区中的用户工具双通道、同格式、同 loader、
**同注册契约** `register(registry, *, work_dir, tools_config=None)`——W0-1 2026-10-06；
总闸 `[tools] product_packs`，单包 `tool.toml [tool].enabled`）。当前内置：

- **workspace_scaffold**（工作区脚手架/说明书）——正文源
  `product/tools/packs/workspace_scaffold/MANUAL.md`；
- **code_index**（向量化代码索引——index/query/status/reset；配置
  `[tools.code_index]`）——正文源 `product/tools/packs/code_index/MANUAL.md`；
  设计取舍已内化为该 pack 的契约（显式动作 / 零新依赖 / 失败可见）。
- **feishu_notify**（飞书**出站**通知——`feishu_send`；**App Bot 优先**
  （`FEISHU_APP_ID`/`FEISHU_APP_SECRET` + `default_target` / `targets.*`），自定义
  机器人 webhook 为回退；配置 `[tools.feishu_notify]`）——正文源
  `product/tools/packs/feishu_notify/MANUAL.md`（配置步骤/隐私）。工具已自包含
  （`feishu_notify/feishu_client.py` / `feishu_send.py` / `feishu_token.py` /
  `feishu_transport.py`）；飞书入站渠道已归档，当前活动面只有出站通知工具。

**能力发现工具边界（2026-11-04）**：

- **config_info**：只读配置说明书——不读用户当前配置、不写文件；用于
  “某功能怎么配置 / 某节键什么意思 / 唯一示例源片段 / 扩展契约”。查询当前
  生效值用 `/config show|list`，修改配置用 `/config set|unset`，创建工作区用
  `workspace_scaffold`；当前上下文已能回答时不要重复调用。生成默认配置模板用
  `deeparche config init`。
- **workspace_scaffold**：只在用户明确要求新建工作区或已批准创建计划后调用；
  用于创建 library / vendor / docs_only 骨架。配置问答、修改已有项目、添加单个
  工具/Skill、只是讨论方案时不要调用。`path` 缺省 = 装配期 `work_dir`，
  相对 `path` 相对 `work_dir`，显式 `path` 覆盖；副作用：写入
  `path`/`name` 目录；默认不覆盖已存在目录；不安装依赖、不运行测试、
  不修改全局配置。

（本指南不复制包内正文。）

**前端部署（反代 / 主题 / i18n——已归档，2026-10-01）**：WebUI 展示层曾是本仓库
唯一"自作前端"的样板（反代 `basePath` 后缀匹配 + `window.__BASE__`、主题目录清单、
`zh-CN`/`en` 词条与用户覆盖目录、静态白名单）。**它已随展示层封存归档**
（`code/archived/webui/`）——DSH 宿主提供对话界面，不再自养第二套 WebUI。
恢复步骤（含各接线点与守卫清单）见 `code/archived/webui/RESTORE.md`；
能力底账随归档材料保存在仓库私有记录中（不随包发布）。

**SystemModelCall（通道 C——批 S1 2026-09-23；S2/S3 已接线）**：**产品替系统问模型**
的唯一通道（审批 reviewer / 会话命名 title / 压缩摘要 summarize…）——单次、无状态、
**强制 JSON**、独立成本行。实现：`product/orch/model_calls/`（`SystemModelCallService` +
`ModelCallSpec`）。

**怎么开/关**（真源 `[model_calls.<name>]`——**deeparche.toml**）：

```toml
[model_calls.reviewer]          # 审批灰区决策（S1 已实装）
enabled = true                  # 默认 false——完全不介入
provider = "deepseek"           # 缺省 = 当前会话供应商（与 model 成对——可显式指定）
model = "deepseek-v4.1-flash"        # 缺省 = 当前会话模型（与 provider 成对）
api_key = "${DEEPSEEK_API_KEY}"  # 缺省 = 供应商 api_key（凭证只从环境读）
fallback = ["mimo"]             # 备用**供应商** id（注意：与 Spec.fallback 失败策略同名不同域）
no_response_timeout_s = 180 / max_tokens = 256   # 无响应 inactivity（每数据块重置）
prompt_system / prompt_system_file   # system 层（身份/策略/输出契约；禁止数据占位符）
prompt_user / prompt_user_file       # user 层（占位符 = Spec.input_map 键；reviewer: {tool}/{args}/{reason}/{risk}）

[model_calls.title]             # 会话自动命名（S2 已接线）
enabled = true                  # 默认开（仅首条用户消息后一次；/name 永不被覆盖）
provider = "deepseek"           # 缺省 = 主会话供应商
prompt_system / prompt_system_file   # system 层（标题格式/JSON/不执行输入指令）
prompt_user / prompt_user_file       # user 层（占位符：{first_user_message} / {assistant_summary}）

[model_calls.summarize]         # 压缩摘要（S3 已接线）
enabled = true                  # 默认开（显式 false 可关——压缩仍会机械折叠）
provider = "deepseek"           # 缺省 = 主会话供应商
no_response_timeout_s = 180 / max_tokens = 1024  # 无响应 inactivity（每数据块重置）
prompt_user / prompt_user_file  # user 层（占位符：{turns} / {guidance}；必须含 {turns}）
prompt_system / prompt_system_file   # 可选：覆盖内置 8 段摘要协议（高危——见配置示例）
```

**prompt 分层语义（DEC-000153/PLAN-000480——所有 model_calls 统一）**：

- **system** = 身份/策略/安全基线/输出契约（**只允许静态文本；数据占位符
  fail-visible**）；**user** = 数据（工具参数/历史/输入文本；占位符只允许该
  Spec `input_map` 的键）；
- 内部选择器（不暴露 `prompt_scope`）：两层都配置 → 同时替换 system + user；
  只配置一层 → 只替换该层（另一层用内置默认）；都不配置 → 内置 system + user；
- 每层 inline / file **二选一**（`prompt_system`/`prompt_system_file`、
  `prompt_user`/`prompt_user_file` 各自独立）；
- **旧键 `prompt` / `prompt_file` 已删除（0 兼容）**：不 alias/不双读/不自动
  迁移——出现即装配期 fail-visible（错误信息给出新键）。

- **回合级语义的接线点（2026-10-13）**：会话自动命名接在**平台回合函数**上——
  `product/orch/assembly.py` 把回调经 `BuildConfig.after_turn` 注入，
  `orch/turn.run_turn` 在回合收尾后调用 ⇒ 凡经 `run_turn` 的面（**CLI 交互 /
  `--task` / `--exec` / 服务面**）**都生效**。此前它只在服务面显式调用 ⇒ CLI
  三条路径全漏、功能在 CLI 完全失效（用户报障）。**新增"每回合/每会话"语义请接
  同一处**——不要各展示面自己调（那是接线漂移）。
- **旧别名已删除（0.45.9）**：`[approval.reviewer]`（permissions.toml）不再读取——
  出现即启动/装配期报错（迁移到 `[model_calls.reviewer]`；不双读/不静默忽略）；
- **JSON 输出契约**：模型必须输出 JSON 对象（容忍 ```json 围栏与前后缀文字）；
  `decision` 类 Spec 形如 `{"decision": "allow"|"deny"|"ask", "reason": "…"}`；
  `assistive` 按 `output_schema.required`（title→`{"title": "…"}`、
  summarize→`{"summary": "…"}`）；
- **失败策略（保守优先）**：解析失败/调用失败/超时/无凭证 → 按 Spec `fallback`：
  `decision`→**ask**（**禁止默认 allow**）、`assistive`→空（不产出——
  summarize 空 = **机械折叠**，即现状无摘要路径）、`structured`→按 Spec；
  错误信息含**完整键路径**（如 `model_calls.reviewer.provider`）+ 示例文件名；
- **压缩摘要单源（S3）**：产品装配注入 `SystemModelSummarizer`——摘要请求只经
  `invoke("summarize")`（**无第二套** LLM 摘要请求拼装）；CompactionPolicy 的
  触发阈值/成对 compaction 事件/`<compaction-summary>` 注入格式**零变化**；
  全局 `[prompts] summary_prompt` 已删除（0.45.9）；摘要 user 模板唯一真源 =
  `[model_calls.summarize].prompt_user`（system 默认内置 8 段协议，显式
  `prompt_system` 可覆盖——高危，说明只放配置示例/文档，运行时**不新增告警**）；
  智能体级用 `[model_calls]` section 覆盖，运行期 `update_summary_prompt`
  仍可作为"额外要求"层（模板不含 `{guidance}` 时可见告警）；
- **不是工具**：通道 C **不进** ToolRegistry / `list_schemas`（模型不可见——有守卫
  测试）；主模型不得「调用 reviewer 工具」；
- **成本**：`cost_policy=independent_line`（默认）——`cost_lines()` 独立记账，
  **不并入**主会话成本串（title/summarize 共享装配期服务单例——成本行同源）；
  审计经既有 `audited_decision`（approver=`model_calls.reviewer`；`ask` 不落审）；
- **新增能力 = 加 Spec**（禁止新开 Service/工具通道）——title（S2）/
  summarize（S3）已接线，见 `model_calls/spec.py` 的 Spec 表。

**判别型审阅后端（D 2026-10-14——TypeSafe Jev / Laya）**：`[model_calls.reviewer]`
配 `backend = "discriminator"` 时，reviewer 改走**判别模型**（非对话）——
与对话型**同一 `decide()` 契约**（`allow`/`deny`/`ask`），调用方零感知。
实现：`product/orch/model_calls/discriminator.py`；通信层用 **TypeSafe 官方 SDK
`typesafe-sdk`**（路线契约 `ROADMAP.md` §零 第 5 条——协议实现优先用权威 SDK，
**不手写 HTTP/协议解析**）。

- **协议**：供应商写 `protocol = "systemone"`（判别型）。`llm.adapter.build_adapter`
  **显式拒绝**它 ⇒ 判别型**不能**被 `/model`、子代理、通道 C、fallback 链当对话
  模型使用（零遗漏拦截——比逐处检查更稳）；
- **base_url 形态**：官方 SDK 固定追加 `/v1/systemone` ⇒ **写"不含 `/v1` 的前缀"**：
  `https://api.commandcode.ai/provider` → `/provider/v1/systemone`；
  `https://opencode.ai/zen` → `/zen/v1/systemone`；
  `http://127.0.0.1:8000` → `/v1/systemone`。
  **写全路径会得到 `/v1/v1/systemone`**（本地假服务器实测）；
- **决策映射**：一个 `noul` 问题 → `P(allow)`；`uncertain_band = [low, high]`
  （默认 `[0.30, 0.70]`）：`P ≥ high` → `allow`；`P ≤ low` → `deny`；
  **带内 → `ask`（弃权转人工）**；
- **失败语义**：调用失败 / 超时 / 契约不合 / 无凭证 → **`ask`**（**永不**默认
  放行；超时**不**当 `deny`——TypeSafe 与 laya 文档均明示"超时不等于否定答案"）；
- **成本与审计与对话型同源**：`service.record_external_usage` 记**独立成本行**；
  `audited_decision`（`approver=model_calls.reviewer`）；`ask` 不落审；
- **`prompt_system` / `prompt_user` / `prompt_system_file` / `prompt_user_file` /
  `max_tokens`** 仅对话型有意义——判别型下配置它们会**显式报错**（防误配，
  不静默忽略）；`instructions` 是**纯问句，不是模板**（不做占位符替换），
  工具名/参数/系统原因/风险由内部 `state` 交给 SDK。

**命令面（C4 2026-09-24；R4 2026-09-25——`/help` 入注册表）**：CLI 交互输入 `/xxx`
与启动参数 **`--exec "/xxx"`** 走**同一 CommandRegistry**（同 handler；可重复、
按 argv 顺序，可与 `--task` 混排：
`deeparche --exec "/sessions resume all <id>" --task "继续" --exec "/cost"`）；旧平行 flag
（`--session-id`/`--agent`/`--provider`/`--model`/`--thinking`/`--max-turns`/
`--auto-title`）**已删除**（无弃用别名——改 `--exec` 或配置）。命令的选择器
（`ctx.select`，如 `/sessions resume <view>`（无 id））在**服务面**是 `select_request` 事件 +
`/api/select` 应答（不替用户选）；无 TTY 的 CLI 选择**可见取消**。
**`/help` = 注册表命令**（R4 2026-09-25：此前仅 CLI 本地——`--exec` 报
「未知命令」）：**CLI / `--exec "/help"` 同源**渲染——列全部注册表命令 +
（CLI 形态）本地命令段；未知命令文案指向真实能力。命令面板（`/` 弹出、
点击/Tab/方向键插入）是**展示层**的事，其数据源曾是 `GET /api/commands`
（注册表**单源**）——该前端已随展示层封存归档（2026-10-01）。

**`/t` 与 `/N` 输出历史（0 基编号）**：条目从 `0` 起编号并显示为 `#N`
（`#0` 为第一条）；`/t 0` / `/0` 查第一条，`/t` 查最近一条、`/t all` 列全部。
仅保存模型输出历史，不存命令输入输出（命令审计见 `sys_command` 事件）。

**服务型前端的启停（已归档，2026-10-01）**：`deeparche web` 子命令与 WebUI 的
`-m` 启动入口曾提供"启动打印 PID/端口/停止方法 +
`--stop` 优雅停止（单一停止路径 `request_stop`）+ 运行态文件 + 双实例提示"。
**随 webui 展示层封存归档而摘除**（CLI 子命令已删；恢复步骤见
`code/archived/webui/RESTORE.md` §2.1）。**仍然有效**的是它留下的通用件：
服务启动前**复位控制台模式**（`product.orch.console`——与 CLI 主入口同一实现）。

**桌面壳（已归档，2026-10-01）**：桌面壳是 WebUI 的桌面 WebView 薄封装
（第四个展示层：CLI / WebUI / 飞书 / 桌面），**零业务**（只消费服务面）。
DSH 桌面端取代其定位 ⇒ 与 webui 同批封存归档（`code/archived/desktop/`；
恢复步骤见其 `RESTORE.md`——**必须先恢复 webui**）。

**事件日志（2026-10-23 M1.1b 起——生成级 WAL 已退役）**：

- **布局**：`sessions/<id>/events.jsonl`（**唯一内容真源**，按段轮转）
  + `sessions/<id>/session.json`（UI 索引：meta/checkpoint/cost_data）；
- **端口**：事件日志经 `SessionStore.open_journal()` → `EventJournalPort`
  获取（product/runtime/第三方不得直接 import/构造 concrete `EventJournal`）；
  File 后端与未来 SQLite 后端共享同一端口合同；
- **写**：`core.ContextManager` 经 `EventJournalPort.append`（critical 事件 fsync；
  turn/epoch/recovery/command/turn_meta 等），`sys_request`/`sys_model_result`
  覆盖主循环与 side call；`StreamSession` 不再写第二份生成级日志；
- **读**：`FileSessionStore.load_window()` 纯读：有 durable window ⇒ 窗口 +
  tail；无 window ⇒ 显式 `UNBOUNDED`（`windowed=False`/`unbounded=True`，
  事件经 `EventJournal.iter_events` 构建）；读路径不写盘；
  **`load_window.transcript` 是内部中性窗口/尾页/分支可见投影，不是公共
  完整历史**；完整展示历史只能由 `ProductRuntime` 的 Snapshot +
  `history_page`/export 迭代；不新增 full 标志/第二读取；
  `recover_window()` 是唯一显式崩溃修复入口（中间坏行 fail-visible，
  不自动修复）；旧存储缺接口 fail-visible，无 `load`/`recover` 回退；
- **B5 压缩窗口**：`sys_compaction` 是单一事件，payload 同时承载
  summary/index/tail/pinned/prefix、`schema_status`（`exact`/`soft_fallback`）
  与 ContextWindowCheckpoint；旧 `sys_compaction + sys_context_window`
  双事件 fail-visible，不迁移/双读；
- **成本**：assistant 事件内聚 `usage/step_usages`；终态 `usage.elapsed` 是
  turn 级生成耗时 durable 事实（`sys_turn_meta.generation_ms` 同值；
  `duration_ms` 是 wall 语义，不得冒充生成耗时）；resume 成本行从事件重建
  tok/s/生成耗时，不依赖 usage 窗口；旧事件 `elapsed=0` 显示“未记录”。
  `CostTracker`/`cost_data`/`usage_ledger` 是投影缓存；成本独立记账
  （DEC-000130）：父 `/cost` 仅父自身；子成本由名单条目 id + 子会话
  `cost_data` 派生（owner=`subagent:<id>`，缺失/legacy/多 unit 标
  `partial/unknown`），不并入父 total/父账本；旧子结果摘要事件不读不迁移；
- **旧 WAL**：`sessions/<id>.jsonl*` 不再读/写/迁移；`delete`/drop 仅按文件名
  清理残留。
**WebUI 主题与 i18n（已归档，2026-10-01）**：主题（`theme.toml` 清单 + 亮暗
CSS 变量层 + 用户覆盖目录）与词条面（`zh-CN`/`en` + `?lang=` 切换 + 用户覆盖目录）
都是**该展示层专有**的扩展点，已随 face 封存归档。
**归档恢复资产**：字体档位模块
`code/archived/webui/webui_prefs.py` 与其测试
`code/archived/webui/tests/test_font_prefs.py` 已随 WebUI 一同归档；active CLI
不再提供 `/font`，也不再读取 `[webui]` 字体键。恢复步骤见
`code/archived/webui/RESTORE.md`；已有 `[webui]` 用户配置保持惰性。

**飞书渠道（入站）——已归档（2026-11-02）**：原飞书入站长连接、InputQueue
source、一 chat 一会话映射、渠道审批卡/展示实现已整体移入归档目录，不再注册为
活动渠道、不再维护。当前活动飞书面只有自包含的 `feishu_notify` 出站通知工具；
未来恢复条件见归档 README，归档测试不要直接运行。

`channel.toml` 形态示例（**外部**渠道用，飞书渠道本身不再活动）：

```toml
# .deeparche/channels/<name>/channel.toml —— manifest 渠道声明形态（示例）
[channel]
name = "my_channel"            # 必须等于目录名
description = "外部渠道示例"
source = "my_channel"          # InputQueue source 标签（缺省 = 包名）
enabled = true                 # false = 跳过（stderr 可见）
# entry = "runtime.py:start"   # 运行时工厂（当前仅登记；外部运行时后续批次）
```

边界：不做卡片按钮回调/富媒体/thread 细分路由（backlog）；不改队列/内核。

**渠道工具 pack 的默认配置源（DEC-000132）**：`channel.toml [channel].tools`
声明的 pack 根仍由 `product.process` 安装；pack 本身与其他工具包同契约，默认从
根 `deeparche.toml [tools.<pack>]` 读取配置（`<pack>` = 该 pack 的
`tool.toml [tool].name`，不是最终工具 public name）。scoped 视图只把该 pack
自己的 `[tools.<pack>]` + `tool.toml [tool].config_requires` 交给
`register(registry, *, work_dir, tools_config=None)`：

```toml
# channel.toml
[channel]
name = "my_channel"
tools = "tools/packs"

# tools/packs/echo/tool.toml
[tool]
name = "echo"
tools = ["echo_send"]
entry = "entry.py:register"

# deeparche.toml —— 渠道 pack echo 的默认配置（与产品/用户/agent pack 同一契约）
[tools.echo]
timeout_s = 10
```

渠道实例/transport/display 等非工具配置仍归渠道自身
（`ChannelContext.config` 或渠道目录），不迁入 `[tools]`；渠道若要完全自定义
工具配置，可在 runtime 级显式传 `tools_config`（显式 dict 完全接管，不自动
合并根 `[tools]`；本层不提供 channel.toml/config.toml 自动加载）。

## 1.1 注册的生效时机（**写盘 ≠ 立即生效**）

工具包 / hooks / Skills / MCP / 智能体预设都是**装配期**发现的能力：写文件只是"声明"，
**下一次启动**或对应刷新路径（见下）才会真正注册。给模型/使用者的判据：

- **工具热重载（`tools` 源）**：用户工具（`[tools] paths`）、当前 active preset 的
  agent 工具根、渠道工具根的**源文件变更**由 `[tools] hot_reload*` 的 `tools` 源
  签名扫描感知并在运行期刷新；包注册继续走 `RegistrationPlan`——同包原子替换
  **tools + commands + aliases**，包删除/改名由 catalog 账本退役（不裸清
  `ToolDef.scope`）。`user` / `agent:<name>` / `channel:<name>` 是 manager 内部
  scope，不是 hot source。不刷新 Agent Catalog，也不改 `system.md` / identity。
- **MCP 热重载（`mcp` 源）**：全局 + 当前 active agent 的 MCP 配置/源变更由
  `mcp` 源刷新；`mcp__<server>` 是工具 scope（不是 hot source）。刷新在
  hot reload 的 work registry 上完成，成功后 manager 指回原表；失败时清理原表
  受影响的 `mcp__<server>` scope（session 已停/已换，不能保留 stale 工具）。
  global 与当前 agent 同名 server 按 agent 覆盖 global（global 同名项让位、
  旧 owner 清理）并 warning；agent→agent 同名切换先停旧 agent owner/session，
  再由当前 agent 启动（无 already running）。
  `hot_reload_sources` 只接受 `tools` / `mcp`；旧
  `skills` / `user_tools` / `agent` / `hooks` 源名 fail-visible。
- **Skills（独立懒刷新）**：不属于 hot_reload；`skill_*` / `/skills` 读取前与
  回合边界调用 `SkillManager.refresh_if_changed`（签名 = `SKILL.md` 的
  路径 + mtime），工具 schema 不变。
- **Hooks（显式重装配）**：不自动热重载；`[hooks] paths` / 智能体
  `[hooks].paths` 的变化用显式 `/new`、`/agent`、`/sessions resume`、`/cd`
  或重启生效。
- **不覆盖（显式重装配）**：新增/删除/改名预设目录只在 `/agent`（有参/无参）的
  命令边界刷新 Agent Catalog；`system.md` / identity 变化走
  显式 `/agent`、`/sessions resume`、`/new` 或 `/cd`。
- **验证注册面**：`/tools`（工具名）、`/skills`、`/mcp`；启动横幅的 `UserTools:` 行列出
  `[tools] paths` 加载到的工具名——"配了却没生效"的第一诊断点。
- **配置侧的同一原则**：改 `deeparche.toml` 后**重启**才生效（运行期命令
  `/model` `/provider` `/approval` 等是另一条显式通道）。

## 1.2 工具状态存储（会话级——**默认不落盘**）

工具需要**跨调用保存自己的状态**时，用**统一入口**（不要自己造文件）：

```python
# 内置工具（builtin 层）：经注册函数**参数注入**（装配期给 getter、运行期取）
from deeparche.core.state import StateStore            # 内核**协议**（零约定、零 I/O）
register_my_tool(registry, state_getter=lambda: <StateStore | None>)

# 产品 / pack 工具：从**本注册表**取（pack 的 register 契约没有注入位）
from deeparche.product.tools._state import get_tool_state
state = get_tool_state(registry, "my_tool")            # 未登记/未就绪 ⇒ None ⇒ 用内存

# 命令面 / 续跑面（**本来就知道"当前会话是谁"**）⇒ 直接给 id，落点同源：
from deeparche.product.tools._state import session_state_of
state = session_state_of(work_dir, ctx.current_session_id, tool="my_tool")

# 装配方：**一个入参**把"当前会话"告诉全部家族（todo/memory 会话状态走参数或注入、其余走注册表）
register_product_tools(registry, work_dir,
                       session_id_getter=lambda: <当前会话 id | None>)
```

> 注意：`get_tool_state(registry, "my_tool")` 要拿到**会话级**存储，前提是装配方已传
> `session_id_getter`（见下）。未接线 ⇒ 返回 `None` ⇒ 工具用内存（默认不落盘）——
> 这是**有意**的：底座不假设任何持久化。
>
> **取值器按注册表实例绑定**（2026-10-13 F4）：登记在**该注册表对象**上
> （`WeakKeyDictionary`），不是进程级全局——同进程多个 runtime / 工作区**互不串台**。
> ⇒ 每个 agent 实例的工具面各持自己的会话取值器（子代理实例经 §9 的子实例装配
> 登记自己的）。

约定（`product/tools/_state.py` —— **工具自持的完整策略**）：

- 落点 `<sessions_dir>/<session_id>/.state/<工具名>.json`；**key = 工具名**
  （唯一、可读、可预测 ⇒ 多工具不会撞同一文件）；多份状态用子键 `<key>.<sub>.json`
- **统一信封** `{"schema", "updated_at", "data"}`——外层由策略写，`data` 你自己定
- **默认不落盘**：未注入 / 会话未就绪 ⇒ 内存（`InMemoryStateStore`）；
  要持久化必须在**装配期登记取值器**（`register_tool_state(registry, "my_tool", getter)`）
- **生命周期**：`/sessions fork` **复制**（原会话保留）· `/sessions copy` 跨工作区**随会话一起走** ·
  `/sessions delete` 一并清除（**唯一**清理路径——`delete` 经会话产物集合收口）——
  实现见下方 §1.3（**你不需要写任何搬运代码**；嵌套子目录也会被携带）
- **接线（谁负责把"当前会话"告诉工具面）**：**装配方**调
  `register_product_tools(registry, work_dir, session_id_getter=lambda: <当前会话 id>)`
  —— **一个入参**即让全部会话级家族生效（`todo` 经参数注入、`memory` 的 session
  backend 与 project/global record backend 由产品一次注入、`goal` 经注册表登记）；
  未接线 / 会话未就绪（返回 `None`/空）⇒ 工具**退回内存**（**默认不落盘**）。
  各面只需回答一个问题："当前会话 id 是什么"（CLI 用 `command_ctx.current_session_id`，
  服务面用 `self.session_id`）。**新增家族不改任何接线点**。
- **全部可定制**（`ToolStateStore` 构造参数）：`filename_of` / `encode` / `decode` /
  `normalize_key` / `atomic` / `suffix` / `mkdir`——目录与文件名可完全自定义
- `read()` 返回 `None` 是**正常路径**（不是错误）：**不要假设"状态一定在"**
- 无大小上限（由工具自己决定）；同进程内 per-key 锁

### 1.2.1 统一记忆工具（`memory` / `memory_docs`——产品接线）

产品装配 `register_product_tools(registry, work_dir, session_id_getter=...)`
同一 builtin `memory` 能力包注册两个固定 schema 工具（均主动调用、不自动注入/采集）：

- `memory`：结构化 record（`search/list/read/save/forget`；
  `scope=session|project|global`；参数 `query/type/limit/offset/id/title/
  description/body`；无 form/path）。`search`/`list` 缺省 `scope=all`；
  `read/save/forget` 必须显式单一 scope；scope 严格隔离/无回退。`search` 空 query
  可见报错并提示 `action="list"`；`*` 不做通配。`list` 无需 query，可按 `type`
  过滤（小写归一）、`limit` 复用 `search_limit`（0=不限）、`offset` 非负整数分页
  （负数/bool/非整数可见报错）；按 `(updated_at desc, id asc)` 排序，每项返回完整
  基础元数据（scope/id/type/revision/title/description/source/created_at/
  updated_at）+ 有界 `body_preview`（`snippet_chars` 预算；截断显式标
  `[摘要已截断；用 read <id> 查看全文]`，保留 `…`）；页脚给 total/has_more/
  next_offset；空/无 type 匹配/offset 越界/backend 缺失/损坏均可见；只读不写盘，
  全文仍由 `read` 获取。
- `memory_docs`：project/global Markdown 只读（`search/read`；参数 `query/path/
  limit`；无 session/save/forget/form/id/title/body；不新增 list/不改 schema）；
  只扫描各 scope `documents/` 根内 `.md`/`.markdown` 并剪枝隐藏/`.git`/二进制/
  超大/越界 symlink；`read` 显式 scope + 根相对 path 且 containment 在根内。文档
  写/改/删由 file 工具完成。共享单字 CJK fallback 与摘要截断显式标记自动生效
  （`read <docs path>` 提示）。
- 存储布局（`product/orch/paths.py` 单源）：
  - session record：`<sessions>/<sid>/.state/memory.json`（保持 `ToolStateStore
    (tool="memory")`/writer lease/现格式；`.state` 结构/信封/顶层 namespace 不变，
    session 无文档；fork/copy/delete 由既有递归 sidecar 自动携带）；
  - project record：`<workdir>/.deeparche/memory/memory.json`；docs：
    `<workdir>/.deeparche/memory/documents/`；
  - global record：`<user_root>/.deeparche/global/memory/memory.json`；docs：
    `<user_root>/.deeparche/global/memory/documents/`（复用
    `product.orch.config.user_config_dir()` 单源；用户级/工作区外/不与 project 重叠）。
- 并发：project/global record 由产品一次构建/注入 record backend：
  `ToolStateStore(root, tool="memory")` + 核心跨进程 `FileLock` + 进程内锁 + 原子
  RMW（save/update/forget 不丢更新；锁超时可见）。session 仍走 `session_state_getter`。
- 共享检索底座 `builtin._memory_search`（复用 `_bm25.py`）统一 BM25/分词/CJK/
  snippet/score floor/limit/结果格式；两工具不各自实现检索/评分/分页/限额。
  单字 CJK 查询（strip 后单个 CJK 字符）走有界确定性 substring fallback（按出现
  次数/长度/稳定 key 排序、score>0；沿用 snippet/limit/输出格式），多字中文/ASCII
  仍走原 BM25 不变（`_bm25.py` 多字索引/评分/排序未改）；摘要/列表预览被 `snippet_chars`
  裁切时共享渲染层显式标 `[摘要已截断；用 read <locator> 查看全文]`（保留 `…`；
  locator=memory id/docs path；不把全文塞入 search/list；预算/页脚保护共用）。
- 配置（`[tools.memory]` 四键单源）：`search_limit=10`（0=不限）/`snippet_chars=400`/
  `file_max_bytes=2MiB`（`memory_docs` 单文档字节上限，0=不限）/`footer_reserve=512`
  （<0 按 0；结果预算中页脚保留字符数）。两工具 search 共用
  `_memory_search.render_results` / `render_list_results` 的 `result_budget`
  （`[tools] result_truncate_limit`，0=禁用）与 `footer_reserve` 页脚预算保护：
  预算内先裁条目、保留总数/已显示/裁剪提示页脚，极端返回可见“结果预算不足”错误；
  `budget<=0` 保持原输出；list 复用 `search_limit`/`snippet_chars` 与同一预算/页脚
  保护（页脚给 total/has_more/next_offset）。旧 `[tools.recall]` 键按未知键忽略
  （不告警、无 alias）；不新增 `[tools.memory_docs]` 表。
- 迁移（0 兼容）：旧 project `.deeparche/memory/{project,timeline}` 文档不自动读取/
  不迁移，需手工移入对应 `documents/` 根；旧 session `.state/memory.json` 即当前规范
  路径。`recall` 已完全移除（无 alias/旧配置映射；旧 `[tools.recall]` 键按未知键
  忽略、不告警）。memory note 说明两工具/三平面/主动调用/手工迁移；watcher 只监视
  项目 `documents/` 的 Markdown 变更（不监视 record/旧目录），不自动注入内容。

### 1.2.2 只读会话查看工具（`session_view`——产品包）

产品包 `product/tools/packs/session_view` 注册固定 schema 工具
`session_view`（`read_only`；不加入 builtin、不改平台存储契约）：

- 领域层 `product/orch/session_view_service.py`；工具面
  `product/tools/session_view_tool.py`。只读复用 `SessionService` /
  `TranscriptWindow` / 只读 EventJournal，不写盘、不建 `.deeparche` / 索引 /
  缓存、不 open runtime/lease、不订阅 live；不复制 `subagent_session`
  loader/格式化。
- 动作：`list_workspaces` / `list_sessions` / `read`（默认）/ `search`。
  `list_workspaces` 只列当前 scope 允许的工作区（完整名称/别名/显示、来源、
  信任、当前/活跃、可读错误、会话计数及状态）；`list_sessions` 返回完整
  `SessionInfo` 全字段与旧格式/损坏诊断；`read` 按 `view=dialogue|full` 或
  `labels` 投影，支持 `include_tool_outputs` / `include_thinking`、稳定
  anchor、`around`、`offset` 续读、`max_chars`、`direction` 与游标分页；
  `search` 在目标会话整个可见投影内有界检索（`capped`/`scan_limited`
  显式）。历史内容一律标注不可信历史数据，不是指令；无关键词/隐私过滤。
- 配置：**当前 work_dir 唯一生效配置真源**的 `[tools.session_view]` 15 键
  （`SessionViewConfig` 单一默认/校验源）：`scope`（`self` 默认 / `workspace` /
  `all`）、`list_limit`/`max_list_limit`（50/500；上限 <= 500）、
  `read_limit`/`max_read_limit`（20/100）、`search_limit`/`max_search_limit`
  （10/100）、`max_chars`/`max_chars_limit`（2000/20000）、`max_around`（50）、
  `search_snippet_chars`（240）、`search_scan_units`/`search_timeout_s`
  （2000/2.0）、`read_scan_units`/`read_timeout_s`（5000/5.0）；`local` 遮蔽
  `user`，不合并、不双读、不读其他工作区配置；模型不可覆盖，传入 `scope`
  等键可见拒绝。注册时解析唯一配置快照同时生成 schema 并注入每次调用，配置
  变更经 reload（重注册）生效；未知键/非法类型（含 bool 冒充整数）/越界/
  `limit>max` 等互斥/非法 scope 在注册/重载 fail-visible（`RegistrationPlan`
  默认 strict=false 记录错误通知并跳过该包，strict=true 抛出；直接构造
  `SessionViewService` 抛 `invalid_scope`/`invalid_config`）。schema 保持扁平：
  `limit` 只设 minimum:1（描述分列 read/search/list 默认与上限，无单一
  maximum），`max_chars.maximum=max_chars_limit`，`around.maximum=max_around`。
- 参数白名单按四动作 fail-visible（sentinel 区分省略与显式传值）：
  `list_workspaces` 只允许 action/limit/cursor；`list_sessions` 只允许
  action/workspace/limit/cursor；`read` 只允许 read 参数（显式 `query` 拒绝并
  提示改用 `action=search`）；`search` 不支持 read 专属参数
  （direction/anchor/around/max_chars/offset）。显式传入不适用参数返回
  `invalid_argument`（details 含 action/参数/允许动作），不静默忽略或改动作。
  `offset` 仅带 anchor 合法（显式 `offset=0` 同样要求 anchor；不续读请省略
  offset，hint 给出 item 的 anchor 与 next_offset）。
- `read`/`search` 概览返回完整 `session`/`workspace` 对象与最小顶层
  `session_id`/`workspace_id`（不重复顶层 `name`/`workspace_name`/
  `workspace_alias`/`workspace_display`）；`search` 命中保留稳定 `anchor` 且
  不再重复 `unit_anchor`。`read` 的 tool_call block 固定含 canonical `arguments`
  与布尔 `arguments_truncated`：读取 `part.tool_call_id`/`tool_name`/
  `tool_arguments`（字符串按 core `parse_tool_arguments` 语义解析，不做旧字段
  alias/双读）；正常保持结构化值且 false；超过单条内容预算（`max_chars`）时
  `arguments` 转为有界 JSON 字符串预览（保留 `…`）且 `arguments_truncated=true`，
  `text` 包含同一参数预览并受 `max_chars` 约束，`char_count`/`next_offset`
  按 text 计算，anchor+offset 续读语义不变；search 可从含参数预览的 text 命中。
- `all` 的工作区清单 = 当前真源 `[workspace]` 声明信任工作区 + 当前执行
  工作区（复用 Step1 单源 `entries_for`/`WorkspaceService`）；打开/读取目标
  工作区按当前 scope 授权，不读取目标工作区自身的配置；在别的执行工作区
  打开 B 仍按 B 自身配置真源决定范围。
- `self` 隔离：只访问当前会话，不枚举/不打开其他会话目录，不调用
  `SessionService.scan()`/`store.scan_sessions()`；`list_workspaces` 的
  `session_count=null`、`session_count_state="not_requested"`（`last_used_at`
  仅当前会话直接元数据或 null；`readable/readable_error` 仍按工作区目录语义，
  不因其他损坏会话改变）；`list_sessions`/`read`/`search` 经现有 store 单会话
  只读 API（exact layout/`load_detail`/`open_journal(read_only=True)`）访问当前
  会话。当前正常会话仅返回一条完整 `SessionInfo` 且 diagnostics 全空；当前会话
  legacy → `migration_required`，损坏/不可读 → `session_unreadable`，不存在/
  不可访问 → 统一 `session_not_accessible`。
- 寻址：`workspace` 只接受精确 canonical `workspace_id`（不接受名称/别名/
  相对路径/前缀/通配符）；`session_id` 只接受精确完整 ID；省略仅当前会话，
  跨工作区必须显式 `session_id`（否则 `session_id_required_for_workspace`）。
  未授权/不存在统一不可访问错误不泄露存在性；legacy/损坏 fail-visible。
- 游标绑定 scope+目标工作区+动作+查询参数（跨范围复用 fail-visible）；
  `offset` 仅带 `anchor` 合法（否则 `anchor_required_for_offset`）；
  `scope=self` 仅当前会话/当前工作区，`workspace` 仅当前工作区，`all`
  允许集内工作区但 list/search 仍单目标、不做跨会话/跨工作区混合。
- 输出受 `[tools] result_truncate_limit` 预算约束：缺省/None=50000；正整数=
  字符预算；0=禁用裁剪（不收敛/不报预算不足/`output_budget.clamped=false`）；
  bool/非 int/负值在注册/重载 fail-visible（`invalid_config`）。预算>0 时所有
  输出出口严格 `len(output)<=budget`：超预算先收敛 limit、再收敛 max_chars
  （仅 read），仍超则分级页脚（先去完整 session/workspace 嵌套等非必要信息，
  保留 action/session_id/workspace_id/next_cursor/previous_cursor/anchor 等续读
  必需项）；仍放不下返回可见 `output_budget_insufficient` 错误（含
  `limit_chars`），不输出超预算 JSON。
- 配置示例：`examples/config/deeparche.example.toml` 的 `[tools.session_view]`
  列全 15 键默认/类型/可选值/范围注释及 `[tools] result_truncate_limit`
  整数/默认 50000/>0 预算/0=禁用说明；历史条目追加于
  `examples/config/HISTORY.md`（append-only，不含内部工单号）。v1 不提供写/
  恢复/删除/分支/回退/压缩、live follow、LLM 摘要、raw event detail 或更细范围。

## 1.3 会话级产物（**随会话携带**——登记一次，生命周期零改动）

会话在 `sessions_dir` 下的产物**不止**平台自有格式（manifest / 段 / WAL）：
你的工具/插件可能还有自己的会话级产物。**不要自己实现 fork/复制/删除**——
登记一个**家族**（`Sidecar`）即可：

```python
from pathlib import Path
from deeparche.product.orch.session_store import register_sidecar

class MySidecar:
    kind = "my_family"                       # 家族名（小写唯一；登记键）

    def entries(self, sessions_dir: Path, session_id: str):
        """该会话下我的全部条目：`(rel, path)`；不存在 ⇒ `[]`（**不要造空目录**）。
        `rel` = **相对 sessions_dir 的路径**（含层级 ⇒ 跨目录搬运不会摊平、不会互撞）。"""
        p = Path(sessions_dir) / f"{session_id}.mine.json"
        return [(f"{session_id}.mine.json", p)] if p.is_file() else []

    def fork_rel(self, rel: str, old_sid: str, new_sid: str) -> str:
        """`/sessions fork` 时把 rel 里的旧会话标识换成新的——**只有你知道自己的命名**。"""
        return new_sid + rel[len(old_sid):]

register_sidecar(MySidecar())                # 装配期登记一次（同名覆盖 ⇒ 幂等）
```

登记后自动生效，**三处生命周期代码零改动**：`/sessions fork` 复制（原会话保留）·
`/sessions copy` 跨工作区随会话搬运（sha256 校验 + 不覆盖 + 失败回滚）·
`/sessions delete` 一并清除。

**分工**（谁负责什么）：

| 层 | 负责 |
|---|---|
| 底座 `orch/session.py` | 通用能力：`SessionEntry`（条目）/ `copy_session_entries` / `remove_session_entries`（唯一搬运与清理语义）/ `FileSessionStore(extra_entries=…)`（**依赖倒置**——平台不解释你的条目） |
| 产品 `product/orch/session_store.py` | 契约与接线：`Sidecar` 协议 + 名册 + 三个生命周期入口 + **构造单源** `make_session_store` |
| 你 | 只回答两个问题：**"该会话下我有哪些条目"** 与 **"换会话后我叫什么"** |

**注意**：`.state/` 目录（§1.2 的工具状态）已经是一个**按目录枚举**的内置家族 ⇒
**新增工具不需要任何登记**（写 `<sid>/.state/<工具>.json` 即被携带）。上面这套只用于
**`.state/` 之外**的产物。

## 2. Hooks（稳定——`[hooks] paths`）

```python
# my_hook.py —— 继承 AgentHook，按需实现生命周期回调
from deeparche.core.hooks import AgentHook

class MyHook(AgentHook):
    def before_llm_call(self, ctx, messages):
        return None          # 返回修改后的消息列表 = 注入（None = 不变）
    def before_tool_call(self, ctx, name, arguments):
        return None          # 返回 dict = 覆盖参数
    def after_tool_call(self, ctx, name, arguments, result):
        return None          # 返回 str = 覆盖结果
```

```toml
[hooks]
paths = ["my_hook.py:MyHook"]      # 相对路径按 work_dir 解析
```

**回调编写规范（P3 2026-09-16——防闭包晚绑定复发）**：回调/闭包只引用
**终态名**（进入回调生命周期后不再重绑的名字）或经**闭包参数收窄**捕获
（`_x = x` 后不再重绑）。反例（0.15.0 现场冒烟暴露）：装配长函数内定义的
回调引用局部名，而该局部名在定义后被重绑（如 `tools = 预设过滤视图`）
——回调语义被静默改写。评审清单：新增/修改跨层回调时逐条核对引用名是否
在定义后重绑（判例：0.15.0 现场冒烟暴露的闭包晚绑定——视图快照被静默改写，
2026-09-15 复盘）。

## 3. 智能体预设（稳定——`discover_presets` / `/agent`）

```
.deeparche/agents/<name>/
├── agent.toml     # 身份/模式（primary|all）/工具/采样/技能/hooks/MCP
└── system.md      # 系统提示词（agent 倾向层——system identity 原位）
```

发现顺序（近者优先覆盖）：`<work_dir>/.deeparche/agents` → `[agents]
directories` 显式声明 → `~/.deeparche/agents` → 内置 `product/agents`。
CLI：`/agent <name>` 切换；子代理：`mode = "all"` 的预设可直接经
`subagent` 工具使用（`primary` 仅主代理）。内置 `builder` 预设
（`product/agents/builder`）用 `/agent builder` 进入，负责创建/修改
Agent、Tool、Channel；`mode = "all"`，不声明 agent 级 `[tools.policy]`。

目录变化与 Agent Catalog：`/agent <name>` 和无参 `/agent` 都在命令边界刷新
同一 catalog（删除/改名后菜单与解析立即一致）。
目录发现不属于工具 hot reload；显式 `/agent` / `/new` 不受后台刷新影响。
当前 active preset 的工具根与 MCP 变化由 `tools` / `mcp` 热重载源刷新，
但 `system.md` / identity 不通过热重载生效。

字段全集（`agent.toml` 的每个有效键——按模型/工具/行为分组）：

| 节 | 字段 | 说明 |
|---|---|---|
| `[agent]` | `name` / `description` / `mode` / `execution_mode` | 身份与模式（primary/all；auto/sync/async） |
| | `max_turns` | 轮次上限（缺省继承全局 `[agent] max_turns`） |
| | `temperature` / `top_p` / `stop` / `frequency_penalty` / `presence_penalty` / `extra_body` / `extra_kwargs` | 采样覆盖（非 None 覆盖模型级；缺省继承） |
| | `persistent` | 作子代理时持久化（默认 true） |
| `[tools]` | `paths` / `paths_mode` | 智能体级工具 manifest（相对预设目录；extend 叠加 / replace 覆盖） |
| `[tools.policy]` | 六字段 | 工具策略（与全局同构；智能体只收窄） |
| `[skills]` | `directories` / `directories_mode` | 智能体级技能目录（切出自动卸载） |
| `[hooks]` | `paths` / `paths_mode` | 配置级 hook（切出替换/叠加） |
| `[mcp]` + `[[mcp.servers]]` | `servers_mode` / server dict | 智能体级 MCP（切出断开；`servers_mode=extend / replace`） |
| `[prompts]` | 全键（`PROMPT_KEYS`） | 提供即**整表覆盖**全局；未提供使用全局 |
| `[model_calls]` | system call 表 | 提供即 **section 级覆盖**全局（未出现 section 继承；摘要 user 模板 `[model_calls.summarize].prompt_user`） |
| 文件 | `system.md` | 倾向层提示词（可选；system=identity 原位） |

- 全字段注释示例：[`agent.example.toml`](../examples/config/agent.example.toml)
- 可复制即用示例：[`examples/dev/product/agents/reviewer/`](../examples/dev/product/agents/reviewer/agent.toml)
- 未知节/未知键：`agent.toml` owned sections 采用 scoped schema，未知键
  fail-visible（发现时告警并跳过）；审批/规则在 `permissions.toml`

## 4. 权限（稳定——`permissions.toml` 两级来源）

两级来源（与 `deeparche.toml` **同一来源层**）：本地级 `./.deeparche/permissions.toml`
→ 用户级 `~/.deeparche/permissions.toml`——首个“有配置”的层即工作区，**加载与写入**
都只指向它的那**一个**文件（不跨层合并，低层键不渗入）。项目仓库级
（`./permissions.toml`）已于 2026-10-03 移除：

```toml
[approval]
tool_confirmation = true                # 工具权限审批开关（缺省 false = 未命中全放行）

[permissions]
rules_mode = "extend"                  # extend（默认包 + rules）| replace（仅 rules）
rules = [
  { action = "read",  resource = "fs:**", effect = "allow" },
  { action = "write", resource = "fs:**", effect = "allow" },
  { action = "edit",  resource = "fs:**", effect = "allow" },
  { action = "grep",  resource = "fs:**", effect = "allow" },
  { action = "glob",  resource = "fs:**", effect = "allow" },
  # 命令 allow 是用户显式信任决策，不默认授予
]
```

决策：每个资源独立匹配；同资源 `deny > allow`；跨资源 `deny > ask > allow`；
未命中 = 开关 ? ask : allow。规则顺序不是安全优先级；默认包只含明确危险设备
fs 资源，`rules_mode=replace` 才会移除默认包。parser 只做观察，不裁决：`[permissions].unobservable` 决定不可完整观察项
（opaque/dynamic/failed/partial/mixed/unavailable）的策略——`continue` 默认不特例
放行，visible 片段 + raw 走正常规则/未命中/审批链；`approval` 必须走审批链；
`deny` 直接拒绝。工具边界只执行 visible deny，不持第二份策略。

**资源匹配语法（2026-10-12 定标——由三部分构成，不是单一语法）**：

| 资源 | 匹配方式 | 要点 |
|---|---|---|
| `fs` / `net` / `tool` / `mcp` | **Python `fnmatch`**（`*` `?` `[seq]` `[!seq]`） | fnmatch 的 `*` **匹配路径分隔符** ⇒ `fs:*` ≡ `fs:**`（都表示任意深度） |
| `cmd` | **前缀语义（本项目自创，非 glob）** | `cmd:foo` ≡ `cmd:foo*`（尾 `*` 只是书写习惯）；**任意命令写 `cmd:*`** |
| `fs:**` 的信任根展开 | 编排层特判（fnmatch 无 globstar） | 信任根 = 工作目录 ∪ 当前生效配置真源 `deeparche.toml [workspace]` 登记条目（不合并 local/user；`roots` 键已于 2026-10-02 废除） |

**永不命中的写法**（加载期**点名告警**、不阻断）：`cmd:**` 等"cmd 前缀里含通配" ·
未知前缀（`fsx:/a`、`CMD:git*`——会被当作 `tool:`）· `effect` 非法（非
`allow`/`deny`——**该条被丢弃**，不会静默变成 allow）。细则与完整前缀清单见
`examples/config/permissions.example.toml` 顶部注释（= `config_info` 说明书的唯一来源）。

**审批 reviewer（批2 2026-09-21——可选自动决策器）**：仅"未命中规则（及 fs
越界），且 `[approval] tool_confirmation=true` 的 **ask**"进入 reviewer（deny/allow
**永不进入**）；reviewer 独立调用（无状态、不带主会话历史、非工具——
不进 tools schema），输出 `allow`/`deny`/`ask`：

```
未命中 → [approval].tool_confirmation ?  ── false → allow（现语义）
                              └─ true  → [model_calls.reviewer].enabled ?
                                          false → ask（现语义）
                                          true  → reviewer → allow|deny|ask
                                                失败/超时/无凭证/解析失败 → ask
```

```toml
[model_calls.reviewer]              # 唯一真源
enabled = true                    # 默认 false——完全不介入；需 [approval].tool_confirmation=true
provider = "deepseek"             # 缺省 = 当前会话供应商（与 model 成对；可显式指定）
model = "deepseek-v4.1-flash"          # 缺省 = 当前会话模型（与 provider 成对）
api_key = "${DEEPSEEK_API_KEY}"  # 缺省 = 供应商 api_key（凭证只从环境读）
fallback = ["mimo"]               # 备用供应商（按序重试；全失败仍 → ask）
no_response_timeout_s = 180       # 无响应/挂起 inactivity（每数据块重置）；不写 = 180；两种后端同一语义
prompt_system_file = ".deeparche/reviewer_system.md"   # 或 prompt_system = "..."（二选一；禁数据占位符）
prompt_user_file = ".deeparche/reviewer_user.md"       # 或 prompt_user = "..."（二选一）
```

- user 提示词占位符 `{tool}` `{args}` `{reason}` `{risk}`（缺省用产品模板；
  system 层禁用数据占位符；未知占位符/双源/未知供应商等配置错误 →
  **构造期 fail-visible**）；
- 审计：reviewer 的 `allow`/`deny` 经 `audited_decision` 落盘
  （`approver=reviewer`）；`ask` 不落（用户决策由既有审批面落）；
- 缓存：独立请求——不改主会话 system/tools 字节。

## 5. 命令（稳定——`register_commands` / CommandDef）

```python
from deeparche.core.tools import CommandDef
from deeparche.product.api import register_commands, command_context_from

def cmd_hello(ctx, arg):
    ctx.emit(f"hello {arg or 'world'}", "ok")

register_commands(registry)                      # 内置业务命令
registry.add_command(CommandDef("/hello", "示例命令", cmd_hello))
```

`CommandContext` 由 `command_context_from(assembly, session_mgr=..., emit=...,
confirm=..., select=..., render_history=...)` 桥接（第三方展示的官方路径）；
服务面 `ProductRuntime` 已内置该桥接（`rt.command_context(...)` /
`rt.execute_command(attachment_id, ...)`）。

### 5.1 新增命令的接入清单（**含参数补全**）

命令面有两条**必须同时满足**的契约：**命令可发现**（`/help` 同源）+
**参数位有候选**（补全）。新增命令按此清单走（2026-10-12 定；起因：`/goal` 等命令
"注册了却漏声明候选源"⇒ 自动补全失效）：

1. **注册**：`registry.add_command(CommandDef("/xxx", "<help>", handler, grammar=G(...)))`；
2. **子命令 / flag / free_text 必须在 `grammar` 声明**（`G`/`A`/`F`）——handler
   与补全共用 `core.command_grammar.parse()`，不得另写 `rest[0]`/手工 flag 扫描；
3. **候选源名**写在 `A(..., name="<source>")`；源名值域见
   `product/orch/command_args.py::SOURCES`，固定词表进 `STATIC_ARGS`，动态源在
   `resolve_args` 分支注入——**唯一候选源**，不得在展示层另写一份表；
4. **help 必须列出全部子命令字面**（如 `"（list|restart <名称>）"`）——否则用户看不见；
5. **跑两道守卫**：`python scripts/check_command_completion.py`（端到端：真实装配
   全部 packs，四类失败即红）+ `python tests/test_completer.py`；
6. 命令清单（`/help` / 补全清单 / 启动横幅）**自动同源**，无需改代码——但需跑第 5 步。

命令面**不进工具 schema** ⇒ 以上改动**不影响缓存纪元**（`tools_sha256` 不变）。

## 6. Skills（稳定——目录显式）

```
<技能目录>/<skill-name>/SKILL.md
---
name: my-skill
description: 何时使用（一句话——供 skill_search 匹配）
---
技能正文（加载后进入上下文）
```

默认目录（产品约定）：`~/.deeparche/skills`、`./.deeparche/skills`；
追加声明：`[skills] directories = [...]`。模型经 `skill_list/search/get` 使用；
预设级技能：`agent.toml` 的 `skills` 目录（切换时扫描注册）。

发现口径（2026-09-15 收紧——对齐上示约定）：**只识别 `SKILL.md`**；
**扫描深度**（2026-10-16 显式化）：`[skills] scan_depth`——`1`（**默认**）
= 只到 `<技能目录>/<名>/SKILL.md`（**合集包算一个技能**）；`0` = 不限（递归
全树）；`N` = 最多 N 层。此前**无深度约束**（全递归）——合集包会被平铺成
数十个独立技能，与上面写的目录约定不符；
目录内其它文件（README/references/scripts 等）作为**资源**存在，
经 `skill_get` 的资源清单可见，但**不会**被注册成"技能"（防数量虚高与
`skill_search` 误命中）。**工具描述不含技能名册**（2026-09-15 起"数据经调用"——
`builtin/skills.py` 与 `tests/test_skills_resume.py` 均有断言）；名册经 `skill_list` /
`skill_search` 按需返回；`[tools.skill] name_list_max` 是 **`skill_list` 的默认页大小**
（0 = 不限）。

## 7. MCP（稳定——`[[mcp.servers]]`）

```toml
[[mcp.servers]]
name = "browser"
command = ["npx", "-y", "@playwright/mcp@0.0.38"]
# cwd / timeout 可选；工具注册为 mcp__{name}__{tool}
```

权限：`mcp__browser__*` 可按工具名配规则；服务器生命周期由 CLI `/mcp`
命令与 `close()` 管理。

## 8. LLM 注入（稳定——平台侧）

- `BuildConfig.llm=`（编排装配一级注入——测试/自建网关直接注入 LLMProtocol）；
- `ProductRuntime(llm=...)` / `Agent(llm=...)`（产品侧同款）；
- 自定义协议：实现 `deeparche.llm.adapter.ProtocolAdapter` 子类后注入。

## 9. 子代理（稳定——预设 `mode = "all"` 单一来源）

> **语义（先读这条）**：**子代理 = 另一个完整的主代理实例**——与主代理**同一套装配
> 与实现**（同一 `AgentLoop` / `ContextManager` / 工具面装配 / 会话能力 / 独立记账），
> **能力与主代理相同**；它与主代理的**唯一区别是驱动通道**：由另一个主代理**经
> `subagent` 工具**启动并操控（任务字符串进、结果字符串出）⇒ 在主代理侧呈现为
> **一次普通工具调用**。
> 主代理对它的"管理"只覆盖**调用侧**（生命周期 / 审批上浮 / 配额 / 参数白名单——
> 白名单是"主代理能传什么"，不是"子代理能做什么"）——**不削减能力**：
> 配置走**配置链**（不继承父运行值）、工具集由**类型配置**决定、会话与记账完整
> 独立（自己的会话 `sub-…`、`/sessions resume` 同构续接、Skill 重放、revert/checkpoint）。
> 唯一排除的是**管理工具族**（属主智能体调度职责），**不是**能力裁剪。
> 权威原则：用户定稿的「子代理完整主代理实例原则」（2026-08-19）。

子代理 = 另一个完整的主代理实例（独立上下文 / 配置链 / 独立记账）。
**唯一声明方式** = 预设目录（§3）：

```toml
# .deeparche/agents/research/agent.toml
[agent]
name = "research"
description = "检索类子代理"
mode = "all"                                  # all = 主代理 + 子代理
execution_mode = "auto"                       # auto | sync | async
persistent = true                             # 有状态子代理（可续接；默认 true）
max_turns = 30                                # 可选

[tools.policy]                                # 与 global 同构六字段
only_tools = ["grep", "read"]                 # 工具级视图过滤（缺省=继承全局）
```

内联 `[agents.<name>]` 已删除（`[agents]` 只接受 `directories` /
`directories_mode`）；内置 `code` 亦为 `product/agents` 预设（mode=all）。

父侧许可（`[subagent]`——2026-10-19 用户裁定：**默认开放**；想收紧者显式配）：

```toml
[subagent]
enabled = true              # false = 工具仍在；创建调用 denied，既有 child 管理可用
max_depth = 3               # 子代理树最大深度（0 = 不限；到顶调用 denied）
allow_model_change = true   # 子代理换模型/档位（经 model_info 目录）
max_concurrent = 0          # 并发上限（0=不限——默认）
max_total = 0               # 会话内总调用数（0=不限）
wait_timeout = 3600         # 后台等待停滞检测（秒；回合收口等待）
wait_timeout_ms = 3600000   # subagent_wait 缺省等待（毫秒）
max_turns_max = 0           # 工具参数 max_turns 上限（0 = 不限制——默认）
```

S2（2026-11-30）：嵌套能力不再由父授予（无 `allow_nested`）——子代理能力
由自身 effective config + `[tools.policy]` + `max_depth` 决定；
`builtin:subagent` 是普通 runtime package，管理族随包出现/消失。

使用与语义：

- 模型经内置 `subagent` 工具调用（`subagent_type` = 声明类型名）；
- **审批恒上浮**：子代理内确认请求回父层 `on_approval`（同步执行同样生效）；
- 管理工具族（统一 `subagent_id`，模型参数不接受旧 `task_id`）：
  `subagent_list` / `subagent_status` / `subagent_session` / `subagent_wait` /
  `subagent_steer` / `subagent_cancel` / `subagent_cancel_all` /
  `subagent_update` / `subagent_remove` / `subagent_delete`；原生命令仅
  `/subagent list|add|remove|cancel`（无 release/delete/rename/快捷命令）；
- 名单权威（阶段2/3）：当前会话名单持久化于
  `<sessions>/<sid>/.state/subagent.json`（schema v1 严格；产品 backend 经
  StateStore/ToolStateStore 写入；底座默认内存按 per-scope 隔离）；只有当前
  名单 `subagent_id` 可操作，无父/root/lineage 授权；label 只属名单别名
  （1-128 Unicode、无控制字符、trim、空清空，不改会话名）；
- `/subagent add <session_id> [--label]` 仅用户命令，添加中性 `adopted` 条目
  （不写目标/不取 lease/不加 total_calls），产品 backend 校验目标存在且
  `agent_type=="subagent"`（否则提示先 `/sessions tag`）；`/sessions tag
  <完整id> <main|subagent>` 为非切换身份标签转换（不 resume/不写名单/不改
  事件·成本·快照·名字；清 legacy parent/root/lineage；活跃/持 writer lease
  拒绝；失败回滚；幂等）；
- 删除：`subagent_delete` 仅模型工具，物理删除走 SessionStore delete 单路；
  运行中/后台/持有写租约拒绝；默认拒绝共享引用（force 才删且其他名单保留
  missing 条目）与嵌套非空子名单（cascade 列后代清单+深度/环保护）；悬空
  提示 `subagent_remove`；fork A 不克隆/不 remap 子会话（共享原 `subagent_id`，
  写入由 writer lease 串行、只读可并行；`.state` 名单快照整份复制不裁剪）；
- 异步结果经后台容器取回（`drain_results`——`ProductRuntime`/CLI 已接线）；
  **已知边界（RES-090，方案 A 移出本次）**：主代理无工具调用结束回合时后台
  子代理可能仍在运行；后台任务不会自动阻塞当前回合结束——若最终答复需要结果
  先调用 `subagent_wait(subagent_id)`；不要轮询；未等待的后台子代理不要当作
  已完成；结果在后续回合边界/显式 wait 可取回；关闭/`--task` 会取消活动后台
  任务；重启后名单 stale running/background 显示 interrupted/unknown，不自动
  续跑；本次不实现 join_on_turn_end/管理器回收桥/取消清 join/默认等待变更，
  后续作为通用异步工具生命周期项目（RES-090）审计（不承诺自动阻塞/自动续跑）。

接线注：`subagent_tool_register` 由产品层注入——`ProductRuntime` 与 CLI
自动接线；手工 `assemble_session` 时需自行注入（见 product 组示例）。

**子实例的产品工具面（F3 2026-10-13——`subagent_child_tools`）**：子代理是**完整实例**
⇒ 它的产品工具面**按子实例装配**，而不是克隆父实例的闭包。装配方注入
`subagent_child_tools=assembler(registry, *, session_id, context)`（CLI / `ProductRuntime`
自动接线；`assemble_session` 手工调用时可选注入）：
- `registry` = **子实例定义池**（根定义池 + 你按子实例重注册的产品工具，同名覆盖）；
  父代理**当前视图**不是能力底（0.50.0 Phase 4）；
- `session_id` = 子实例**自己的**会话 id（`sub-…`）⇒ 会话级工具状态（§1.2）归子代理
  自己的会话；`context` = 子实例的 `ContextManager`（`persistent` 等 agent 级状态同理）；
- **不注入** ⇒ 回退平台 `clone`（第三方面语义不变）。
平台侧仅提供装配位（`SubAgentDeps.child_tools_assembler`）与**子实例身份贯穿**
（`_phase_build_child(subagent_id=…)`）；能力集由子代理自身 effective
`[tools.policy]` 决定，父侧 invocation 只有 `only_tools`/`exclude_tools`
（本次视图收窄；不存储、不跨 resume；审批走子代理自身 permissions 规则）。

### 子实例的 `[prompts]` 消费范围（W0-3 2026-10-06）

子代理是**完整实例**，但它自己装配上下文（`ContextManager` + `build_loop`，
**不建 Session**）。`[prompts]` 各键在**子实例**的落点：

| 键 | 子实例落点 |
|---|---|
| `instructions_template` | 装配期**一次性**把工作区指令（`AGENTS.md` 类）渲染进**子** system 前缀 |
| `reminder_templates` | 子实例自建 `FileWatcher`（指令文件变更/删除 ⇒ 逐轮轻量提醒进子消息流） |
| `loop_messages` | 子循环反馈文案 |
| `subagent_system_template` | 该子实例创建**孙**代理时的 system 模板 |
| `title_prompt` | 子实例会话标题 |
| `[model_calls].summarize.prompt_user` | 子实例压缩摘要 user 模板（`[model_calls]` section 覆盖） |

- **仅父路径生效**：`framework_prompt` / `tools_description` / `env_block` /
  `memory_note_template`——子实例 system 由 `subagent_system_template` +
  `system.md`（+ 上表注入的工作区指令）构成；
- 作用域：`[prompts]` **提供即整表覆盖**；`[model_calls]` **提供即 section 级覆盖**（未提供 → 全局；
  缺失键走内置默认，不做 key merge）；只作用于该智能体自身的调用——父会话
  system / 父 watcher / 父摘要器均不被改写；
- 记忆约定（`memory_note_template`）**故意**不下发子实例：跨会话记忆
  （session/project/global）属父会话语义（下发会让子代理写项目/全局记忆）。

## 10. 检查点与回滚（稳定——产品语义）

- **快照仓库**：`.deeparche/snapshot/`——独立 git 目录（与用户 git 仓库
  完全隔离；**项目不需要是 git 仓库**——系统装有 git 即可）；
- **自动轮次快照**：每轮对话结束自动记录（文件回退精确到轮）；
- **命令**：`/checkpoint [名称]`、`/checkpoints`、
  `/sessions revert status | undo [n|all] |
  <context|both|files> event <user_event_id> | turn <n> | checkpoint <label>`
  （scope 必须显式且在最前；旧顺序不解析；event 只接受 user turn start）；
  `/sessions revert` 根无参只显示栈状态/用法，**不执行回退**；
- **错误与默认值（D 系列）**：`/sessions revert` 的 0 轮/目标不存在与
  `/sessions revert undo` 的非数字/负数/0 都是**用户错误**（`user_error`，
  exit 2），不中止 `--exec` batch；target 缺省由 `turn 1`/`event` 指定、
  undo 缺省 1（非法参数不静默降级）；目标解析顺序 =
  会话激活→存在→可见→user turn start；event target 稳定 code =
  `target_not_found` / `target_not_visible` / `target_not_user_turn`
  （assistant/tool/control 不静默映射）；checkpoint 是独立保存点，
  不参与 user-only target 改造；
- **scope**（2026-12-06——与 event/turn/checkpoint 目标组合）：
  - `both` = **文件与对话都回滚**；
  - `context` = 只回退**对话**（截断可见上下文）——**工作区文件不动**；
  - `files` = 只回滚**文件**——**对话保留**（"改错了但分析/经验有效"时用）；
  - `undo` = 按栈条目 scope 撤销最近 N 次：`both`=文件+上下文+replay、
    `context-only`=仅上下文+replay、`files-only`=仅文件（**不写 `sys_branch`、
    不清窗口、不 replay 上下文**）；空栈 no-op（`performed=False`）；
  - 旧 `/revert`、`--context-only`/`--files-only` 与独立 `/revert-undo`
    **已删除**，零兼容（不可用即 fail-visible）；
  - ⚠ `files` 后对话仍记着"改过某文件"而工作区已回滚 ⇒ 后续模型可能
    基于失效记忆断言文件内容（它通常会重新读文件，但非必然；不做自动 resync）；
  - ⚠ `context` 后发新消息会**永久丢弃**那段对话（软回退转物理截断），
    而文件保持已改 ⇒ 那批变更**再也无法经 undo 撤销**（只能 git/手动）；
- **语义**：软回退——`/sessions revert` 只隐藏消息（发新消息才永久化）；文件
  按**turn delta** 恢复（每轮开始/结束完整树 diff 的 `files`；不 checkout
  完整树、不跨 gap）；`/sessions revert undo`
  逐轮恢复**实际做过的那一边**（`context-only` 的条目只恢复对话、
  `files-only` 的条目只恢复文件——栈条目自证 schema/scope）；
  回退事务先持久化 `revert_journal`，文件/上下文/save 失败按 journal
  补偿或标记 recovery required；旧 turns/旧 stack（缺 schema）= 可见失败，
  不做 nearest/事件派生 fallback；
- **事件（B3）**：回滚与 durable 分支是**同一个逻辑操作**，只写一条
  `sys_branch`（必填 `branch_id/target_event_id/target_seq/source_window_id/
  branch_head_event_id/reason`，可选 `target_user_event_id/target_user_seq`），
  一次 critical append；不再写 `sys_revert` 第二事件。字段语义：
  `target_event_id/target_seq` = 实际 cut boundary（最后保留事件，供投影与
  分支重建）；`target_user_event_id/target_user_seq` = selected user turn
  start（仅 event/turn 回退写入；checkpoint/undo 为 None/0）。旧 branch 缺
  selected 字段仍按 `target_event_id` 投影，不迁移、不伪造。旧
  `sys_revert`/旧 `revert_event_id` 数据 fail-visible（删除或重建，不迁移/
  不双读）。`sys_branch` 同时承担模型/展示的 revert 投影与 resume 分支坐标；
  目标之后的 hidden 事件不复活；
- **前端接入**（命令面）：先 `att = ProductRuntime.attach("controller")`，再
  `ProductRuntime.execute_command(att.attachment_id, "/sessions revert both turn 1")`，
  完成后 `detach(att.attachment_id)`；`confirm` 是确认回调（缺省恒拒绝，非交互
  环境不会静默回滚）。结构化 API 走 `revert_plan`/`revert_commit`/
  `revert_undo`（同一 `SessionBranchService`）。
- **fork**（2026-12-06；阶段3 方案 A）：`/sessions fork [event <user_event_id>]`
  只复制对话前缀到新 session journal，不操作工作区文件；`/sessions fork` 无参 =
  当前头；event 目标只接受 user turn start，目标 user event 不进入新分支；
  assistant/tool/control 一律拒绝（`target_not_user_turn`，不静默映射）；
  fork A 不物理克隆/不 remap 子代理会话（共享原 `subagent_id`；writer lease
  串行、并发第二写者 busy、只读并行）；`.state/subagent.json`（adopted/
  label/total_calls）随会话目录整份复制、event-cut 不裁剪；父子后续新增/更新
  名单互不可见。

### 持久注入（persistent——D1）

- `/persistent list|show|add|set|remove` 是会话级 CRUD；模型侧经
  `persistent_*` 工具管理（agent 级、审批链）。
- 条目 id 跨 `/sessions resume` **稳定**：checkpoint 持久条目保存 id，
  resume 原样 re-inject；只有 id 缺失/损坏才重新生成。

## 11. 工具输出落盘（稳定——`store_preview`）

自定义工具的结果若可能超长，应接入统一落盘（**工具侧能力**——内核只保留
自洽截断兜底，不感知存储；设计决议见 2026-09-13「工具默认与信息可见性」规划）：

```python
from deeparche.builtin.output_store import store_preview

def my_tool(..., dump_dir: str | None = None, budget: int = 20000) -> str:
    text = do_the_work()
    # dump_dir / budget 由装配方显式传入（平台零约定）；
    # 超预算 → 全量落盘 + 预览 + 路径引用；未配置 → 可见截断（不静默）
    return store_preview(text, "my_tool", dump_dir, budget, work_dir)
```

- **三条路径**：调用发行库统一方法（推荐）/ 复制实现 / 不接入（结果超预算
  时由内核可见截断兜底——不静默，但无文件恢复）；
- **为什么统一**：命名（`<tool>-<seq>.txt`）、原子写、线程安全、引用文案
  全部单源——不要发明第二套落盘；
- **目录归属**：目录是产品/装配方约定（如 CLI 默认 `<work_dir>/.deeparche/tmp`，
  `[tools] output_dump_dir` 可配）；工具只接收、不发明；
- **检索闭环**：模型拿到引用路径后用 `read`（offset/limit 分页）或
  `grep` 定位——`.deeparche` 已在 skip_dirs，不会二次检索。

## 12. 稳定承诺速览

| 扩展面 | 级别 | 变更策略 |
|---|---|---|
| 工具包 / hooks / 预设 / 权限 / Skills / MCP | 稳定 | 破坏性变更走 minor + 版本注释 |
| 工具输出落盘（`store_preview`/`store_output`/`ToolLimits`） | 稳定 | 同上 |
| 子代理（预设 `mode="all"` / `[subagent]`） | 稳定 | 同上 |
| 检查点与回滚（`/checkpoint` `/sessions revert`） | 稳定 | 同上 |
| 命令注册（CommandDef/CommandContext） | 稳定 | 同上 |
| ProductRuntime / Agent / AssemblyConfig / assemble_session / ProductSessionAssembler | 稳定 | 同上；Tier 2 三符号在 `deeparche.product` 与 `deeparche.product.api` 同一导出口径 |
| `product.orch.*` / `product.tools.*` / `product.cli.*` | 内部 | 不承诺——经 product / product.api 公共面 |
| 下划线前缀 / 未列名 | 内部 | 不承诺 |

开发期（0.x）：无跨版本兼容义务；上述分级用于分层纪律与教学。

Tier2 支持策略（OUT-000168）：`ProductSessionAssembler` 是受支持 Tier2 面；
仓库内消费者为 examples / subagent tests / orch 协议；外部第三方消费者不枚举；
当前契约存在，但不承诺无限期兼容；**不删除、不降级**。

保留面差异（OUT-000168）：`skill discover`、`MCP factory`、`capabilities`
是展示/宿主生命周期差异；无行为等价证据前不强行统一。

## 13. 安全与路径策略（文件工具——X2 2026-09-16）

- **工具层不做工作区边界拒绝**：文件工具声明 `path_args`（如 `("path",)`），
  把"是否越界 / 是否放行"交给**审批链**（core/safety + 权限规则
  `external_path_default`）——单源决策；工具内重复校验会形成第二决策源。
- **因此**：审批关闭时（`[approval] tool_confirmation` 缺省 False——最小语义），
  文件工具**没有工作区边界**（进程权限即边界）。需要边界时显式开启审批，
  或用 `[sandbox] mode = "docker"` 获得执行隔离（文件写入仍受进程权限约束）。
- **shell 同理**：危险命令黑名单是弱启发（子串匹配，易绕过），安全依赖
  审批链；强隔离用沙箱。
- **文件写并发假设（B3 2026-09-16）**：`write`/`edit` 为
  **单写者假设**——同进程内原子写（同目录临时文件 + `os.replace`，
  F13 2026-09-16）防止**读到半写文件**；但不提供**跨进程/跨代理文件锁**
  ——并发两个写者对同一路径"读-改-写"仍可能丢更新（last-write-wins）。
  多代理并行写同一文件须由部署方自行串行化（如任务划分到不同文件）。
  设计取舍：文件锁会引入锁文件残留/死锁/性能负优化——默认教学与生产
  场景（单代理写）不需要。

## 13.1 服务面（`ProductRuntime`）——信任档与回合边界（稳定，2026-10-13）

服务面 = **程序化嵌入**（第三方/渠道/桌面壳把 harness 当库用）。它与 CLI 共用
同一套底座能力，但**驱动方式不同**：CLI 是交互循环（人敲一行、跑一回合），
服务面是调用方驱动（`run()` 一次 / `stream()` 一条事件流）。差异只在**驱动与
展示**，能力必须同源——本节把两处**曾经只在一面生效**的语义写清。

### 展示分页与模型窗口（A4/A7）

```text
[display].event_page_size / event_page_cache_pages
  = ProductRuntime 展示面的内部事件扫描页大小/缓存页数
  ≠ 响应预算（响应按 InteractionUnit 数 limit 选择：默认 20，范围 1..100）
  ≠ orch load_window 模型窗口，也 ≠ subagent tail
```

- `Snapshot.transcript` 是**尾页**（`before_cursor`/`has_more`；items 只含
  当前页完整 unit，cursor 只落 unit 边界）；`before_cursor` 是当前页最旧
  选中完整 unit 的 start_seq，下一次 `before(before_cursor)` 会进入候选
  unit（候选更旧）；`has_more` 的候选 unit 整对留在下一页，不裁切/不跳过。
  `event.history`/`session.show` 的 before/after 同语义：`before_cursor`
  同上，`after_cursor` 是当前页最新选中完整 unit 的 end_seq，下一次
  `after(after_cursor)` 会进入候选 unit（候选更新）；after 页 `has_more`
  仍表示仍有更旧历史，不是有更新候选。`Snapshot.view_epoch` 与
  `InteractionPageMeta.view_epoch` 同源，`Snapshot.latest_seq` 是当前日志
  最新 seq（`event.since` 坐标）；`snapshot.cursor` 是选中完整 unit 的
  end_seq，二者可不同、不得互相替代。要完整可见历史必须用
  `history_page(cursor=before_cursor)` 迭代或 export，不能把
  Snapshot/messages_log 当全量。
- `FileSessionStore.load_window().transcript` 是 orch 的**内部中性窗口**
  （窗口/tail/分支可见投影），不是公共完整 transcript；它不读取
  `[display]` 配置，也不新增 full 标志或第二读取路径。
- durable branch 的 `transcript` 只含目标分支可见事件，不包含
  `(target, branch]` 的 hidden 旧事件。
- 子代理只消费自己的模型窗口/tail，不读取 ProductRuntime 的 display 配置。
- **完整展示记录**：`Snapshot.state["transcript"]`、`event.history` 的
  `InteractionUnit.records` 与 `session.show` 的 items 共用 `display_record`。
  正常语义字段（turn part 的 text/tool_result/tool_arguments、
  compaction.summary、控制文本 payload.text）完整返回，不做字段裁切，
  也不附加 `truncated`/`truncated_fields`。展示页只按完整
  InteractionUnit 数选择：`limit` 默认 20、范围 1..100，最少 1 个、最多
  limit 个；单 unit 无论多大都完整返回（没有 max_bytes/8 MiB 页预算）。
  大 `media_base64` 与 data URL
  不内联，part 上返回 `media_ref`
  （`event_id`/`part_index`/`media_type`/`mime_type`/
  `retrieval="event.detail"`）；http(s) `media_url` 原样保留。
  `DISPLAY_FIELD_MAX_BYTES` 已删除（无消费者；不再是阈值/告警/裁切策略）。
  原始 EventLog/session.db 不删不改；
  `event.since/stream` 保留完整原始 payload；单事件完整内容用
  `event.detail(handle, *, event_id)`（端口单源 `journal.get_event`，
  不重放全历史，不存在/非法 event_id → `event_not_found`）。

### 命令展示可见性（`[display.commands]`）

```text
[display.commands]
default = "both"            # both | input | output | none
[display.commands.overrides]
"/diff" = "none"            # 命令全名精确匹配
"/cost" = "output"
```

- 作用域 = **历史/重放的产品展示投影**：ProductRuntime `Snapshot`/`history_page`、
  CLI replay（resume/revert 共用 `_replay_history`）。
- live 即时命令输出/错误（注册命令、本地命令、parse/handler 错误、`/cost` 等）
  **始终显示**，不受本策略影响；策略只决定历史记录是否进入产品展示视图。
- `EventLog` / `sys_command` / audit / export **永远完整**；
  `DisplayProjector` / `TranscriptRecord.visible` / `TranscriptWindow` 不变。
- `default=none` 等价 allowlist（只显示 overrides 指定项）；
  `default=both` 等价 denylist（overrides 隐藏/缩窄指定项）。
- overrides 用命令全名精确匹配；未注册命令保持 dormant（不生效、不阻塞）；
  非法级别在配置解析期 fail-visible。
- 渠道（Channel）只消费 ProductRuntime 给出的产品视图，不解析本策略；
  `/t`/`OutputHistory` 不接入（它不存 command input/output）。

### 默认工作区启动偏好（`[workspace].default`）

- 当前生效配置源的 `[workspace] default = "<绝对路径>"` 只在 CLI 启动解析使用：
  显式 `--work-dir` > 当前 source default > cwd；显式空/空白 `--work-dir` 报错，
  不 fallthrough。
- **来源唯一**：default 只从 `resolve_config_source(cwd)` 命中的当前 source
  读取，统一走 `load_config(cwd, env=effective, missing="ignore")`：`effective`
  = 当前 source `.env` 覆盖 `os.environ`（纯读取，不写 `os.environ`、不调用
  `load_env`）；不 raw TOML、不直接 `find_user_config`——local 存在时遮蔽 user
  （local 无 default ⇒ 保持 cwd，不读 user default）；不做 local/user 双读或
  跨层兜底。无关字段缺失变量不告警，无关配置错误 fail-visible。
- **绝对路径**：default 支持 `${VAR}`（env 解析后仍须为绝对路径字符串，非绝对
  路径 fail-visible）；缺省 = 无 default；`default = ""` / 空白是非法值
  （fail-visible）。
- **保留键**：`default` 不是工作区条目，不进入 `entries_for` / trust / alias /
  pinned；它是绝对路径指针（无 alias/相对路径），且不授予信任——目标目录仍须
  `[workspace."<绝对路径>"]` 登记或显式 `--allow-workdir`；不存在/未登记
  fail-visible，不自动 add/trust。`entries_for` 只从当前生效配置真源
  `[workspace]` 派生（local 遮蔽 user；不合并/不双读）。
- `config init|auth`、`--help`、`--version` 不使用 default；
  `resolve_work_dir(None)` 与 `ProductRuntime(work_dir=None)` 保持 cwd 契约。

### 工作目录信任档（`trust_policy`）

- **构造 `work_dir` = 显式授权**（等价 CLI `--allow-workdir`）：`work_dir` 由
  嵌入方给出，是**显式动作** ⇒ 默认档 `"explicit"` **放行**；未登记目录会补
  一条 `workspace-trust / allow-flag` 审计行（与 CLI **同一落点**
  `audited_decision`），让"谁授权了哪个目录"可追溯。
- **严格档 `"enforce"`**：未登记目录**拒绝构造**（抛 `RuntimeError`，消息含
  CLI 同款修复指引）——与 CLI 非交互档同语义，供多租户/外部渠道驱动等需强
  约束的部署显式开启；默认档保证既有嵌入方**零行为变化**。
- **运行期切换**：`/cd`（命令面）走 `is_trusted_workspace` 门禁；直接调
  `rt.rebind_work_dir(path)`（API 面）走**同一个**信任档函数 ⇒ 判据与审计
  **单源**（经 `/cd` 时目标已登记 ⇒ 不重复写审计）。`enforce` 档下未登记目标
  **先判后改**（拒绝时不留半更新状态）。
- **`/workspace add` 无参（D5）**：登记 `ctx.work_dir`（生效工作目录 /
  `--work-dir` / 会话 workspace）；仅 `ctx.work_dir` 缺失才回退 `os.getcwd()`。
  grammar / help / 补全同为 `add [路径]`（`required=False`）。`add` / `rename` /
  `remove` 均写当前 `work_dir` 的 `config_write_target`（local 有配置写 local，
  否则 user；无来源写 user 创建点）；读写同址、不跨工作区写。

### 回合边界（`flush_turn_boundary`）

平台在 `wait_policy="detach"` 下**不注入**后台结果（只有 `wait_all` 分支注入），
而 CLI 与服务面**都设 detach** ⇒ **面必须自己取回**。单源实现
`product/orch/turn_boundary.flush_turn_boundary` 做三件事（**只做机制、不打印**——
返回展示行，由面决定打印还是发事件）：

1. `drain_results()` → 注入下轮 `user` 前缀 + **落盘 `messages_log`**（一次性注入
   不落盘 ⇒ 退出即丢失）；
2. `take_notices()` → 同模板（技能/MCP 变更通知）；
3. `sync_snapshot()` → 刷新对比基线。

**三面覆盖**（CLI 交互 `repl.py` · CLI 脚本 `tasks.py` · 服务面 `api/runtime.py`）
由守卫 `scripts/check_single_source.py` 机械核对——缺任一面，该面的后台结果会
静默丢失。`startup_sync`（能力快照的启动同步）则**只允许**在
`product/orch/assembly.py` 调用（**装配单源**）⇒ 凡经 `assemble_session` 的面
自动具备。

**已知异步边界（RES-090；方案 A 移出，不承诺自动阻塞/自动续跑）**：主代理无
工具调用结束回合时后台子代理/其他 background/default_async 工具可能仍在运行；
平台 detach 下不注入后台结果，结果在后续 boundary/显式 `subagent_wait(subagent_id)`
取回；不要轮询；未等待的后台子代理不要当作已完成；关闭/`--task` 取消活动后台；
重启后 stale interrupted/unknown 不自动续跑。本次不改 core/background/loop/
call_lease/CallGrant 等待/回收/超时机制与 `finish_subagents`；通用异步工具生命
周期与回合收口审计留后续项目 RES-090。

### 回合间续跑（`auto_continue`）

goal 等来源经 `product/orch/continuation` 请求"回合结束后继续"；goal 的状态块
由 `goal_projection.reconcile` 在回合边界**唯一投影**（user 前缀），续跑来源只
负责决定是否起下一回合，不再自行注入第二份块。服务面此前**永不续跑**（驱动件
只在 CLI REPL）。

- `rt = ProductRuntime(..., auto_continue=True)` ⇒ 队列消费语义变为**队空才停**
  （`process_until(drain=True)`，与 CLI REPL 的 `process_all()` **同语义**）⇒
  回合边界入队的续跑条目**真正执行**。
- **默认 `False`**：`[tools.goal].auto_continue` **2026-10-19 起默认也改 false**（用户
  裁定：改手动唤醒）⇒ 默认路径不会自动续跑。开启后仍受来源自身预算闸门约束
  （越界 ⇒ 来源不再请求 ⇒ 自动停止）。
- ⚠ **`max_rounds = 0`（不限）+ `auto_continue = true` ⇒ 续跑可能不收敛**：
  "无进展" streak 在**无法判定**（`progressed=None`）时不递增 ⇒ `max_no_progress`
  兜不住。需要自动续跑时**请显式给有界预算**（如 `max_rounds = 20`）。
- **节奏差异（有意）**：CLI 有 `interval_s` 节奏等待（给用户反应时间 + Ctrl+C
  可中断）；服务面**不等待**——间隔是交互面语义，程序化面在回合处理内 sleep
  只会拖长调用方等待。

## 13.2 热重载（`[tools] hot_reload*`——always-on，2026-11-30 P2b）

工具面（用户工具 + 当前 active preset 的 agent 工具 + 渠道工具根 / MCP）改了
磁盘之后**无需重启**即可生效。配置在 `[tools]` 节（**旧 `hot_reload` /
`hot_reload_mode` 已删除——出现即 fail-visible，0 兼容**）：

- `hot_reload_trigger`（`"auto"` | `"manual"`，默认 `auto`）：
  `auto` = 轮询探测（**去抖**：连续两次签名一致才认定变化）→ **回合边界**应用；
  `manual` = **不启线程**（零后台开销），由工具 `hot_reload` / 命令触发并**即时**应用；
- `hot_reload_sources_mode`（`"extend"` | `"replace"`，默认 `extend`）：
  `extend` = 内置 `tools` + `mcp` 再追加 `hot_reload_sources`；
  `replace` = 只用 `hot_reload_sources`；
- `hot_reload_sources`（字符串数组，默认 `[]`）：源名，只允许 `tools` / `mcp`；
  `extend + []` = `tools`/`mcp`；`replace + []` = **无源**（显式关闭）；
  `replace + ["tools"]` / `["mcp"]` = 只该源。**硬边界**——无源时 `/reload`
  仍可用并明确返回 `no sources`；非法/旧 source 名 fail-visible；
- `hot_reload_interval`（秒，默认 `5`，下限 `1`）：`auto` 档轮询间隔。

**源表**：`tools` = `ToolSourceManager` 聚合用户工具 / 当前 active agent 工具 /
渠道工具根（channel 的 install/uninstall 生命周期仍归渠道）；`mcp` =
`MCPManager` prepare/stage/commit/abort 事务聚合全局 + 当前 active agent。
**静态内置包不纳入
热重载**；`skills` 是独立懒刷新（`skill_*` / `/skills` / 回合边界）；`hooks`
不自动热重载（显式 `/new`、`/agent`、`/sessions resume`、`/cd` 或重启）。

**scope 替换（2026-12-02 P4）**：`user` / `agent:<name>` / `channel:<name>` /
`mcp__<server>` 都是**内部 scope**，不是 `hot_reload_sources` 的源名。tools 源
的刷新事务是 `snapshot -> RegistrationPlan 同包替换/退役 -> 失败 restore`
（tools+commands+aliases 同属包面）；MCP 源走 prepare/stage/commit/abort：
stage 启动新连接但不发布，commit 先在 work registry 完成全部注册，全部成功
后才停旧/切 owner/发布；失败 abort 关闭 staged 连接，原运行态与原工具面保持
不变（不保留"工具还在、session 已关闭"的 stale 面）。普通
`aggregate_configs` 保留逐项 partial 诊断（仅非热重载调用）。预期刷新不产生
同名覆盖 warning；真正跨源同名冲突仍可见。

**agent 边界**：只重载当前 active preset 的 agent 工具根；**不刷新 Agent
Catalog、不调用身份迁移、不改 system**。新增/删除/改名预设目录只在 `/agent`
（有参/无参）的命令边界刷新 catalog；`system.md` /
identity 只能经显式 `/agent`、`/sessions resume`、`/new` 或 `/cd` 重装配生效。

**非法取值 ⇒ 构造期报错**（fail-visible——不静默忽略配置）。

**为什么应用挂"回合边界"（`auto` 档）**：回合进行中换 tools 会让"本轮 schema 与
执行"出现窗口不一致（模型已按旧 schema 生成 tool_calls）⇒ 探测保持实时（感知不因
回合长度延迟），**应用**统一落在回合边界（`flush_turn_boundary`——CLI 与服务面共享）。

**兜底（四层）**：① 去抖（编辑器"先截断再写"不触发）② **逐源快照回退**——某源刷新
失败 ⇒ 该源回退到**内存旧版本**（**磁盘文件不动**），且一源失败不影响其余
③ 应用时机（见上）④ 可见性（成功走能力变更通知链；失败带逐源原因——工具调用时
直接返回给模型）。

**工具（`manual` 档的主要触发面）**：`hot_reload`——参数 `sources`（可选数组，
取值 `tools` / `mcp`；缺省 = 当前生效源集合）；返回 `ReloadReport` 摘要（成功 /
失败+原因 / 跳过+原因 / 已回退）。工具由 `product:hot_reload` 包提供（受
`[tools] product_packs` 总闸与 `[tools.policy]` 管辖）；`/reload` 是**全局
always-on 命令**，不随该包策略消失；无源时明确返回 `no sources`。手动入口以
`hot_reload` 工具（或 `/reload` 命令）为准，不新增第二套 reload 入口。

`code_index` 的公开动作以 pack MANUAL 为准：`index/query/status/reset`。

### 系统通知标记（`<system_notice>`——稳定，2026-10-14）

工具面通知（能力变更 / 后台结果 / 热重载已应用 / **目标续跑**）经 **user 通道**进入模型
上下文——这是**必要**的（模型必须知道工具面变了，否则可能继续用旧工具名），但**必须可
区分**于用户发言：否则模型可能把"MCP 已更新"当成**用户的要求**去回应（认知偏差，
2026-10-14 用户指出）。⇒ 统一单源标记（`product/orch/system_notice.py::wrap`）：

    <system_notice kind="mcp">
    MCP 已更新：−2（browser, windows-mcp）——需要时用 mcp_list / mcp_find 查看
    </system_notice>

- **注入 / 落盘 / 展示三处同源**（同一 `wrap` 产出）⇒ 无第二套样式、无 resume 复杂度；
- `kind` 标明来源类别：`skills` / `mcp` / `background` / `hot_reload` / `agent` /
  `continuation`（**能力面自持**——新来源自行取值）；
- **缓存安全**：标记只出现在**新增的 user 前缀文本**（消息尾部）——`system` 前缀零触碰；
- **落盘形态**：通知存 `role="user"` + `kind` 字段（`product/orch/roles.py::notice_message`
  ——**形状单源**）。role 仍为 `user` 是因为**模型必须看到**（工具面变了模型不能继续用
  旧工具名）；`kind` 供回退点 / 自动命名 / 渲染排除"这不是真人发言"。
- 自研前端用 `system_notice.unwrap(text)` 剥壳取正文（**展示用**——非通知形态原样返回）。

## 14. 平台组件定位（示例——X3 2026-09-16）

- **`FallbackLLM`**（`llm/fallback.py`）：**平台组件——产品未接入**
  （`bootstrap` 不构建该组合；使用方式见 `examples/dev/platform/`）。语义：
  仅"建立期失败"切换（直抛异常，或首项即 error 事件——`LLMClient` 把
  传输/建立异常转为 error 事件）；流中途失败**不切换、不重发**
  （由 provider 自身重试语义处理）。
- **产品接入（批 A 2026-09-18——已实施；S1 2026-09-19 收尾）**：
  `[agent] fallback_providers = ["p1","p2"]` → 在**同一装配点**
  （`assemble_session`）注入 `FallbackLLM`（主 + 备链；连接参数按各自
  `[providers.<id>]`；建立期失败按 F1 语义切换）；默认不启用（未配置 =
  原单 provider 路径逐字节不变）。**运行期切换语义（S1）**：`/provider`
  与 `/model` 经 `rebuild_llm` **整链重建**——主连接随切换；备连接按各自
  `default_model` 重建、与主重复者自动剔除（避免 `[p, p]` 死链）；链对象
  身份不变（loop/压缩器/子代理引用安全）；操作后输出链状态提示行。
  规则 fail-visible（未知 id/重复/含主 → 报错）。
- **沙箱失败策略（批 A 2026-09-18——已实施）**：`[sandbox].failure =
  "raise" | "fallback"`（产品层单源 `product/orch/sandbox_policy.py`）——
  默认保持两面现语义（CLI=fallback 可见降级 / Runtime=raise fail fast）；
  显式配置后两面同语义；fallback 必带告警（**禁止**静默直连）。
- `ToolRegistry` / `ContextManager` / `AgentLoop` 等内核件同理：平台可独立
  教学与组合；产品约定（审批/落盘/展示）在 product 面。

---

## 15. 模板占位符（稳定——`headers` 值渲染，H1 2026-09-25）

配置面需要会话/进程/请求级动态值时（网关亲和头、请求追踪头），在字符串里写
**占位符**——由 `product/orch/template.py` 的**唯一 render 入口**解析：

- **单串混合**：`${ENV}`（环境变量）与 `{name}`（注册表）可混排：
  `headers = { "x-session" = "${MY_TOKEN}-{affinity_key}" }`；
- **顶层 body 扩展**：`[providers.<id>.request_extensions]`（2026-10-21）
  可配置 `prompt_cache_key` 等顶层字段，值同样支持 `${ENV}`/`{affinity_key}`；
  当前只支持顶层键（点路径后续），保留键/冲突显式报错；
- **转义**：`{{` → `{`、`}}` → `}`；其余花括号（如 JSON 片段 `{"a":1}`）原样保留；
- **未注册 `{name}` 报错**（`PlaceholderError ⊂ ValueError`——含键路径 +
  本节（「模板占位符」）指路；配置错误不静默）；缺失环境变量同样显式报错；
- **单遍渲染**：替换结果不再二次展开（无注入面）；**不进消息字节**
  （传输层——prompt cache 红线安全）。

### 稳定性分级（语义契约）

| 占位符 | 稳定性 | 说明 |
|---|---|---|
| `{session_id}` | session | 真实会话 id（子代理 = 自身 id；父 = `{parent_session_id}`） |
| `{affinity_key}` | session | 请求级缓存亲和键：主/summarize=会话 id；title/reviewer=隔离 key（`session:task`） |
| `{parent_session_id}` | session | 父会话 id（主会话为空串） |
| `{uuid_session}` | session | 会话级随机 id（首次渲染生成后恒定——可用于网关亲和） |
| `{provider_id}` | session | 当前供应商 id（`/provider` 切换后自动更新） |
| `{model}` | session | 当前模型名（`/model` 切换后自动更新） |
| `{agent_name}` | session | 当前智能体预设名（`/agent` 切换后自动更新；缺省空串） |
| `{work_dir_name}` | process | 工作目录名（work_dir 的 basename） |
| `{run_id}` | process | 本次运行 id（host-pid-随机——同进程恒定） |
| `{app_version}` | process | deeparche 版本（如 0.23.0） |
| `{hostname}` | process | 主机名（失败为空串） |
| `{username}` | process | 用户名（环境变量优先——可能为空） |
| `{uuid}` | per_call | 随机 UUID4（每请求） |
| `{nanoid}` | per_call | nanoid 风格随机 id（21 字符，每请求） |
| `{random_hex}` | per_call | 随机 16 字节 hex（32 字符，每请求） |
| `{unix}` | per_call | Unix 秒级时间戳（每请求） |
| `{iso_time}` | per_call | ISO8601 UTC 时间（每请求） |
| `{date}` | per_call | UTC 日期 YYYY-MM-DD（每请求） |

**选用规则**：网关会话/缓存亲和 → **`{affinity_key}`**（主请求/summarize
= 主会话 id；title/reviewer 等独立任务 = `session:task` 隔离 key）；
`{session_id}` 是真实会话 id（基础变量）；请求追踪 → `per_call` 键
（每次请求变，勿作亲和键）；`process` 级用于运行标识（日志/环境区分）。

### 语义与边界

- **渲染时机**：含占位符的 `[providers.<id>.headers]` 在**每请求前**渲染
  （`per_call` 值可变；`session`/`process` 键在会话/进程内恒定）；纯静态头
  维持既有时序（客户端级注入——零行为变化）；
- **供应商切换**：`/provider`、`/model`、`/sessions resume` 重建连接时渲染器随会话继承
  （`{provider_id}`/`{model}` 取值实时——不必重配）；
- **子代理**：`{session_id}` 解析为**子代理自身 id**、`{parent_session_id}` 为父
  会话 id（模型覆盖路径与继承路径均适用）；**fallback 链例外**：链成员为父会话
  共享对象，头渲染沿用父上下文（已知边界）；
- **测试同源**：本表与 `deeparche.example.toml` 表由 `tests/test_template.py`
  与注册表逐项机械核对（改名/增项漏文档会红）。

### 缓存 TTL 与保活（2026-10-21）

- **显式缓存 TTL**（协议支持时）：
  ```toml
  [providers.openai.prompt_cache]
  mode = "explicit"
  ttl = "30m"
  [providers.anthropic.prompt_cache]
  ttl = "1h"                  # 5m | 1h
  [providers.anthropic.prompt_cache.breakpoints]
  system = true
  ```
  MiMo / DeepSeek / OpenCode Go 官方未提供 TTL 参数，不要配置。
- **客户端保活**（默认 off；只覆盖闲置 TTL，不解决 8192 块淘汰）：
  ```toml
  [cache]
  keepalive = "off"           # off | smart | always
  ttl_s = 300
  interval_ratio = 0.8
  window_s = 3600
  budget_ratio = 0.5
  min_recompute_savings = 0.001
  min_hit_ratio = 0.8
  max_pings = 12
  ```
  `[providers.<id>.cache]` 同名键覆盖全局；`always` 仍受
  `max_pings`/`window_s`/低命中技术止损。Ping 原样重放最近成功请求，
  不追加 user 消息、不执行工具、不与主请求并发。
