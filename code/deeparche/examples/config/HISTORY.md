# DeepArche 配置历史

> 唯一配置时间线；不用于当前配置；当前模板见同目录 `*.example.toml`。
> 发布级历史见 `code/deeparche/CHANGELOG.md`。
> 公开边界：本文件不含内部工单/审查 ID；内部审计记录不随公开包提供。
> 本文件不参与 `example_assets` / `--init` / `config_info` / 运行时。

## 使用边界

- 按时间追加；不覆盖旧事实，不把历史写回当前模板。
- 只记录旧键 → 新键、移除/改名、迁移动作、原因与决策证据。
- 不复制当前模板，不提供当前可粘贴配置片段。
- 当前行为、当前默认值、当前安全警告只留在 `*.example.toml`。

## 2026-12-30 — session_view 能力配置化与输出预算语义收口

- 类型：added / changed
- `[tools.session_view]` 从单键 `scope` 扩展为 15 键完整能力配置：`scope`、
  `list_limit` / `max_list_limit`、`read_limit` / `max_read_limit`、
  `search_limit` / `max_search_limit`、`max_chars` / `max_chars_limit`、
  `max_around`、`search_snippet_chars`、`search_scan_units` /
  `search_timeout_s`、`read_scan_units` / `read_timeout_s`；默认值与范围见
  当前模板。注册时解析唯一能力配置快照并同时生成 schema 与驱动服务；
  配置变更经重载生效；未知键/非法类型/越界/互斥关系在注册或重载时
  fail-visible（不静默回退默认）。
- `[tools] result_truncate_limit` 语义明确为整数：缺省 50000；正整数=输出
  字符预算；0=禁用裁剪（不收敛、不报预算不足）；负数、bool 或非整数在
  注册/重载时 fail-visible。
- `session_view` 参数按四动作白名单校验（显式传入不适用参数返回
  `invalid_argument`，不静默忽略或改动作）；`tool_call` block 固定返回
  `arguments` 与 `arguments_truncated`（超单条内容预算转为有界预览）；
  `search` 命中移除重复 `unit_anchor`；`read`/`search` 概览保留完整
  `session`/`workspace` 对象与最小顶层 `session_id`/`workspace_id`，
  不再重复扁平字段。
- 当前字段/默认/语义以模板与产品文档为准。

## 2026-12-30 — 新增 session_view 只读会话查看工具

- 类型：added
- 新增只读会话查看工具 `session_view`（`product:session_view` 产品包）：
  `list_workspaces` / `list_sessions` / `read` / `search` 四个动作；不写盘、
  不打开 runtime、不订阅 live。
- 新增配置 `[tools.session_view] scope`：允许 `self`（默认，仅当前会话）/
  `workspace`（当前工作区全部当前格式会话）/ `all`（当前执行工作区与当前
  配置真源 `[workspace]` 声明信任的工作区）；范围只来自当前唯一生效配置
  真源，模型参数不可覆盖。
- 会话内容按确定性标签投影（`user` / `assistant_final` /
  `assistant_partial` / `assistant_step` / `thinking` / `tool_call` /
  `tool_result` / `tool_error` / `compaction` / `control`）；默认
  `dialogue` 视图，`full` 或 `labels` 可展开；支持稳定锚点、游标分页、
  单条截断与字符预算。
- 边界：只读；不提供跨会话混合检索、写/恢复/删除/分支/回退/压缩、
  live follow、LLM 摘要、关键词或隐私过滤。

## 2026-12-29 — workspace 信任清单单一真源化与读写同址

- 类型：changed / migration
- 此前 `[workspace]` 信任清单读取并合并用户级 + 本地级两份
  `deeparche.toml`（同路径逐字段覆盖）；`/workspace add|remove|rename`
  固定写用户级，本地级条目 remove 拒绝。
- 现在只读当前 `work_dir` 的唯一生效配置真源（`resolve_config_source`：
  local 遮蔽 user；无来源 = DEFAULTS/无声明）的 `[workspace]`；不双读、
  不合并、不 fallback。local 存在时用户级 `[workspace]` 条目不生效。
- 写操作统一写当前 `work_dir` 的 `config_write_target`（local 有配置写
  local，否则 user；无来源写 user 创建点），读写同址并回读校验；移除
  跨层保留提示与非用户级拒绝逻辑。
- 不迁移、不别名、不兼容旧用户级条目；需要时在新生效真源重新声明。
- 展示口径：配置/权限/.env 候选路径只把生效配置真源标为加载，未生效层
  标注未生效（被 local 遮蔽，不加载）。
- 当前字段/语义以模板为准。

## 2026-12-29 — 记忆工具统一与 recall 移除

- 类型：removed / added / changed / migration
- 移除 `recall` 工具与 `[tools.recall]` 配置表；旧键按未知键忽略
  （不告警、无别名），不做旧键映射。
- 统一记忆配置为 `[tools.memory]` 四键：`search_limit=10`（0=不限）、
  `snippet_chars=400`、`file_max_bytes=2MiB`（`memory_docs` 单文档字节上限，
  0=不限）、`footer_reserve=512`（结果预算页脚保留字符数，<0 按 0；配合
  `[tools] result_truncate_limit`）。
- 共享默认 10/400 与旧 recall 默认 50/1000 的差异保留在本历史文件；
  当前默认/语义以模板为准。
- memory 文档路径：project/global 的 Markdown 文档根为 `documents/`
  （project：`.deeparche/memory/documents`；global：
  `.deeparche/global/memory/documents`）；旧 `.deeparche/memory/{project,
  timeline}` 文档需用户手工迁移，不自动迁移、不双读。
- session memory 仍落 `.state/memory.json`（配置面不变）。
- 说明：历史/迁移原因只留本文件；当前字段/默认/语义只留模板。

## 2026-12-25 — 新增 [approval].command_confirmation

- 类型：added
- 新增命令确认全局开关：`[approval].command_confirmation`（permissions.toml）。
- 语义：`true`（默认）= 命令确认按 presenter 路由；`false` = 全局关闭
  （TTY / 非 TTY / `--exec` / `--task` / 服务面 / 渠道一致，不发布总线、
  不等待）。
- 边界：只控制命令确认；工具权限审批仍由 `[approval].tool_confirmation`
  决定。非法值告警并保持 `true`（不静默关闭）。
- 单点：`CommandContext.confirm` 是唯一门禁；渠道只提供展示实现。

## 2026-12-25 — [approval].enabled 重命名为 tool_confirmation

- 类型：renamed
- `[approval].enabled` → `[approval].tool_confirmation`
- 语义不变：`true` = 工具权限未命中规则 → ask；`false`（默认）→ allow；
  显式 `deny` 规则始终拒绝。
- 旧键零兼容：`enabled` 不再读取（作为未知键忽略，不警告、不报错、
  不迁移）；不保留 alias、不双读、不映射到新语义。
- `/approval mode full|reviewer|manual` 写回 `[approval].tool_confirmation`；
  `/approval status` 显示工具权限审批开关。
- 边界不变：本开关只控制工具权限审批，不控制命令确认。

## 2026-12-19 — 文件工具模型名改为裸动作名

- 类型：renamed
- `file_read` → `read`
- `file_write` → `write`
- `file_edit` → `edit`
- `file_grep` → `grep`
- `file_glob` → `glob`
- 旧工具名零兼容：不保留别名、不做旧名映射；旧 prompt / 配置中的引用
  需用户显式更新为新名。
- `permissions` 的 `file_*` 通配按字面 fnmatch 匹配，不再覆盖新工具名；
  需要文件工具免审批时改为五条显式 allow（read / write / edit / grep /
  glob），或按需只放读类三项。不新增迁移告警，也不做“规则无匹配工具”
  机械告警——用户可自行注册 `file_*` 工具。
- Python handler 名（`register_file_tools` 内部函数）、`builtin:file`
  包名与 `[tools.file]` 配置节名不变。
- 本文件不参与 `example_assets` / `--init` / `config_info` / 运行时。

## 2026-12-06 — 输入历史升级为 workspace API

- 类型：added / changed
- 新增 `[display].input_history_max`（默认 200）与
  `input_history_max_bytes`（默认 1048576）；独立于 `history_max`
  （后者仍是 `/t` 输出历史条数）。
- 输入历史改存 `<work_dir>/.deeparche/input_history`（JSONL，UTF-8，
  workspace-scoped；不进入会话/事件/模型上下文）。
- CLI 不再写包目录 `.deeparche_history`；旧文件不读取、不迁移、不双读。
- 产品 API：`ProductRuntime.input_history / record_input_history /
  clear_input_history`；渠道只经 API 消费。

## 2026-11-30 — hot_reload always-on、skills 独立懒刷新

- 类型：removed / added / changed
- 删除 `[tools] hot_reload` 与 `hot_reload_mode`；改用
  `hot_reload_trigger`（auto|manual）/ `hot_reload_sources_mode`（extend|replace）/
  `hot_reload_sources`（tools|mcp）/ `hot_reload_interval`。
- 源只允许 manager 级 tools/mcp；删除 skills/user_tools/agent/hooks 源；
  旧键与旧 source 名 fail-visible（0 兼容）。
- skills 改为独立懒刷新（skill_* / `/skills` / 回合边界）；hooks 不自动热重载，
  用显式 `/new`、`/agent`、`/sessions resume`、`/cd` 或重启。
- 2026-11-20 条目中的 agent 热源语义已被本节取代；历史保留，不再代表当前配置。

## 2026-11-28 — 工具面策略统一为 [tools.policy]

- 类型：removed / added / config
- 删除 `[tools].allow` / `[tools].deny` / `[tools].disabled_packages`
  与子代理 `tool_allowlist` / `tool_deny`。
- 新增同构 `[tools.policy]` 六字段：`only_resources` / `exclude_resources` /
  `only_packages` / `exclude_packages` / `only_tools` / `exclude_tools`。
- global 与 agent/subagent 先合并为单一 effective policy：only 交集
  （缺省=全部；[]=空集）、exclude 并集、exclude 胜出；agent 多出的 only
  项被丢弃并可见告警。
- 资源/包级拒绝在注册前整包跳过（命令随包）；工具级只过滤模型视图。
- 旧键零兼容：出现即配置错误，不读取、不迁移、不提示兼容。

## 2026-11-25 — persistent 托管项删除

- 类型：added / behavior
- goal 投影的 persistent entry 标 `managed_by=goal:<id>`。
- `/persistent remove <id>` 默认拒绝删除托管项；只有
  `/persistent remove <id> --force` 可覆盖，且会提示可能被重新投影。

## 2026-11-24 — config_compose 旧字段收口

- 类型：removed / config
- 删除 `_REMOVED_FIELDS` / `removed_field_error()` 及 ConfigManager 调用。
- 旧 `permissions.local` / `profiles` / `runtime` / `*_extend` / `*_replace`
  不再被识别、读取、提示或迁移；未知字段走当前配置校验语义。
- 当前 `X + X_mode="extend"|"replace"` 组合语义不变。

## 2026-11-24 — 零兼容残留第二轮

- 类型：removed / config
- `permissions.local.toml` 旧设计不存在：不探测、不读取、不告警。
- 删除 `reject_legacy_prompt_mode` 与 assembly 调用；旧 prompt_mode 配置/
  checkpoint 不再拒绝。
- 删除项目仓库级 legacy 配置/.env 启动提示与 `project_config_path()` 探测。
- 删除 `_warn_legacy_affinity` 旧 `{session_id}` 占位提示；只支持
  `{affinity_key}`。

## 2026-11-24 — 零兼容残留清理

- 类型：removed / config
- 删除旧 `[profiles]/[global]/[runtime]` 权限节识别与告警；只读当前
  `[permissions]`。
- 删除 CLI `[agent]/[model]/[safety]` 遗留键迁移提示。
- 删除 `_run_task_stateful` task-local runtime；`--task` 只走共享
  `_run_task(env, ...)`，会话恢复统一由 `/sessions resume` 命令处理。

## 2026-11-24 — unobservable 三态

- 类型：changed / permission
- 移除 `[permissions].parse_failure`；改为
  `unobservable = "continue" | "approval" | "deny"`。
- parser 只输出 observation/raw/fragments/opaque；工具边界不再持有
  parse_failure/unobservable 策略，统一由 approval 层裁决。
- 迁移：显式配置 `unobservable`；默认 `continue`（不特例放行，
  visible 片段 + raw 走正常规则/未命中/审批链）。

## 2026-11-23 — 命令解析失败策略

- 类型：changed / permission
- 新增：`[permissions].parse_failure = "deny" | "normal"`。
- `deny`（默认）：parser 解析不完整直接拒绝，即使审批开启也不弹审批。
- `normal`：解析不确定性交回普通未命中/审批链；审批关闭 → allow，
  审批开启 → manual/reviewer 既有链；parser 不直接产生 ask。
- 迁移：旧配置无需迁移；未设置时保持 fail-closed 的 deny。

## 2026-11-23 — repo_map 工作区扫描策略

- 类型：changed / config
- 新增 `[tools.repo_map]`：`skip_dirs`/`skip_dirs_mode`、`skip_files`、
  `ignore_files`、`include`/`exclude`、`no_ignore`。
- 与 code_index 共用 `WorkspaceScanPolicy`；固定 SKIP_DIRS 默认保留，
  `skip_dirs_mode="replace"` 时由用户列表接管；max_files 只计最终候选。
- 迁移：未设置时沿用 `.gitignore` + `.deeparcheignore` 与固定默认。

## 2026-11-23 — goal done 注入收口

- 类型：changed / projection
- 旧：active / paused / done 都继续投影目标段，goal_done 有独立终止文案。
- 新：active 投影进行中目标；paused 投影终止块；done 移除目标段，
  不再持续注入，也不再保留 goal_done 注入键/终止块。
- 状态仍由目标状态文件与 `/goal status` 可查；paused 仍可 `/goal resume`；
  done 后新目标用 `/goal set` 重新生成 active 投影。
- 证据：目标投影与命令/回合/恢复路径使用同一状态投影入口。

## 2026-11-21 — 配置层创建与凭证命令

- 类型：changed / behavioral
- `--init --target local`：当用户级是唯一来源时，交互询问是否创建 local；
  非交互环境必须显式 `--allow-shadow`，否则拒绝且不写盘。
- `--init --target user`：存在 local 层时拒绝，避免低优先层遮蔽高优先层。
- `--auth --target local`：auth 不创建配置层；local 不存在时提示先执行
  `--init --target local`。
- `--auth --provider <id> --reauth`：只更新 `.env` 凭证；
  `--reconfigure` 显式更新 provider 定义；两者互斥。
- 迁移：旧的无确认层创建路径不再使用；按当前命令重新初始化。

## 2026-11-21 — disabled_packages 与包目录

- 类型：changed / catalog
- `[tools].disabled_packages` 使用 PackageRef：`builtin:name`、`product:name`、
  `user:name`、`agent:<agent>/<name>`、`channel:<channel>/<name>`。
- `disabled_packages` 只 deny；不覆盖 `tool.toml [tool].enabled`。
- `/tools`、`/config list packages`、`config_info packages/tools` 显示
  category/source/status/config_requires；disabled user/agent 条目可见。
- 迁移：缺失/未激活 ref 继续按 no-op；非法语法 fail-visible。

## 2026-11-21 — Playwright MCP root 启动

- 类型：changed
- 旧：浏览器 MCP 只给出有头默认命令与 headless/isolated 备选，
  root/容器下 Chromium 仍会因沙箱拒绝启动。
- 新：在浏览器示例中补充 root/容器专用命令：
  `--headless --isolated --no-sandbox`。
- 迁移：非 root 继续使用原默认命令；仅 root/容器使用补充命令，
  不默认关闭沙箱。

## 2026-11-20 — 单事件回滚/分支（B3）

- 类型：changed
- 旧：回滚先写 `sys_revert`，再写 `sys_branch`（两事件、两次 durable 写）；
  分支 payload 含 `revert_event_id`。
- 新：回滚与 durable 分支坐标合并为**单个** `sys_branch`，一次 critical
  append；payload 为
  `branch_id/target_event_id/target_seq/source_window_id/branch_head_event_id/reason`。
- 迁移：旧双事件 / 旧 `revert_event_id` 数据 fail-visible（删除或重建），
  不迁移、不双读、不保留兼容分支。

## 2026-11-20 — Agent Catalog 与工具热重载边界

> 已被 2026-11-30 条目取代：agent 热源与 `hot_reload=false` 语义均已删除；
> 本条目仅保留历史事实。

- 类型：changed
- 旧：`/agent <name>` 不重扫目录；hot agent 源重载当前预设并顺带迁移
  system/identity；agent-scoped tools 的变更边界与目录发现边界混在一起。
- 新：`/agent` 有参/无参都在命令边界刷新同一 Agent Catalog；`/agent-new`
  写盘后刷新；删除/改名后菜单与解析一致。
- 新：`[tools] hot_reload_sources` 的 `agent` 只重载当前 active preset 的
  agent-scoped tools（tools/skills/mcp），不刷新 catalog、不改 system/identity。
- 迁移：`agent.toml` 的 tools/skills/mcp 变更可由工具热重载生效；
  `system.md`/identity 变化请显式 `/agent`、`/sessions resume`、`/new` 或 `/cd`。
  `hot_reload=false` 只关闭后台工具刷新，不阻止这些显式路径。
- 证据：当前零兼容语义；不读取旧预设/旧索引。

## 2026-11-19 — 展示事件分页默认值

- 类型：added
- 新增 `[display].event_page_size`：默认 `100`，合法范围 `1..1000`；
  作为 `history_page(limit=None)` 与展示快照尾页的默认页大小。
- 新增 `[display].event_page_cache_pages`：默认 `3`，合法范围 `1..16`；
  只约束派生展示页的内存缓存页数，不写盘。
- 两键的 `0` / 负数 / 超上限均可见报错，不表示“全量”，也不静默夹取。
- `[display].history_max` 仍是输出历史最大条目数，不是事件页大小。
- `events_since` 的默认 `500` / 上限 `2000` 保持为 API 批量常量，不进入配置。
- 原因：展示页大小与缓存页数此前硬编码在运行时；显式配置可避免调用方
  依赖固定默认值，并保持分页/快照/增量读取语义一致。

## 2026-11-18 — 资源级权限裁决

- 类型：changed / migration
- 旧裁决：Rule 任一资源命中 → 单一 effect；全局 last-match；`cmd` allow 可覆盖
  `fs` deny；默认 pack 为 `/dev/**` deny + 安全目标 allow 例外。
- 新裁决：每个 Resource 独立匹配；同资源 `deny > allow`；跨资源
  `deny > ask > allow`；未命中 → `approval ? ask : allow`。
- 默认 pack：只列明确危险设备族（sd/nvme/vd/hd/xvd/mmcblk/disk/mapper/dm/md/
  loop/mem/kmem/kmsg/port），action=`*`；安全目标不生成 deny，也不需要 allow 例外。
- 路径：生成 fs 资源前做词法归一（`//`、`.`、`..`）；仅用于授权分析，不改变执行命令。
- 示例：删除 active `shell_execute cmd:git status* allow`；命令 allow 仅作为用户
  显式信任配置（注释示例）。
- 迁移：同一资源的后续 allow 不再覆盖已有 deny；要改变默认 deny，使用
  `rules_mode=replace` 或收窄 deny 资源；parser 不完整时无审批面为可见拒绝。
- 证据：内部审计记录（不随公开包提供）。

## 2026-11-18 — 相对设备路径按 work_dir 归一

- 类型：changed / security-hardening
- 旧：相对 redirect `../../dev/sda` 不被识别为 `/dev/sda`；在 POSIX 工作目录下
  可能绕过默认设备 pack；`normalize_fs_path` 无 base_dir。
- 新：`normalize_fs_path(path, base_dir=...)` 对相对路径先 join 实际工作目录再做
  `//`、`.`、`..` 词法归一；命令/文件资源消费者传同一 work_dir。
- 无 base_dir 的相对路径抛 `FsPathUnresolved`，由命令适配器转 ask；有审批面
  ask、无审批面工具边界可见拒绝。归一化只用于授权分析，不改执行命令。
- 迁移：shell/process/approval/file_write/file_edit 的授权分析统一使用 work_dir；
  无路径基准的相对目标不再静默放行。
- 证据：内部审计记录（不随公开包提供）。

## 2026-11-18 — 当前事实与历史分离

- 类型：changed / migration
- 范围：`examples/config/*.example.toml`、`examples/README.md`、`HISTORY.md`
- 旧载体：当前模板同时承载当前配置、字段百科、迁移日志与发布历史。
- 新载体：`*.example.toml` = 当前模板；本文件 = 唯一配置历史；README = 导航。
- 迁移：历史日期、旧键、旧默认值、迁移原因与历史裁定移入本文件；
  当前字段/默认值/合法范围/当前风险/可复制示例保留在模板。
- 不迁移：`example_assets` 仍只登记当前 5 个资产；`--init` 不复制本文件；
  `config_info` 不把本文件当当前节，不生成历史片段。
- 证据：内部审计记录（不随公开包提供）。

## 2026-11-18 — 默认危险设备 pack 扩大

- 类型：changed
- 旧规则：默认 pack 仅 `shell_execute/process_start` 的 `fs:/dev/sd*`。
- 新规则：默认 `fs:/dev/**` deny，后接安全目标 allow：
  `/dev/null`、`/dev/stdout`、`/dev/stderr`、`/dev/tty`、`/dev/shm/**`、`/dev/fd/**`。
- 迁移：用户无需改配置；用户 rules 仍排在默认 pack 之后，按 last-match 覆盖。
- 原因：`/dev/nvme*`、`/dev/vd*`、`/dev/hd*`、`/dev/xvd*`、`/dev/mmcblk*`、
  `/dev/disk/by-id/*` 等危险输出未被默认拒绝。
- 证据：内部审计记录（不随公开包提供）。

## 2026-11-18 — 权限单一规则模型

- 类型：removed / renamed / migration
- 旧层：
  - `[profiles.*].rules`
  - `[global].deny`
  - `[global].builtin_deny`
  - `[runtime].rules`
  - `permissions.local.toml`
  - `command_deny_policy` 独立规则源
- 新层：唯一 `[permissions]`：
  - `rules_mode = "extend"`（默认）或 `"replace"`
  - `rules = [{ action, resource, effect }, ...]`
- 迁移：
  - 旧 `[profiles]/[global]/[runtime]` 不读取、不转换；出现即告警。
  - `permissions.local.toml` 不读取；存在时启动可见提示；用户应迁入来源层
    `permissions.toml [permissions].rules`。
  - `builtin_deny` 与独立 `command_deny_policy` 删除；默认安全集改由
    `DEFAULT_PERMISSION_RULES` 注入。
- 决策语义：逐条匹配，**最后匹配生效**；未命中 → `approval ? ask : allow`；
  无 `global_deny` 特权短路层。`action="*"` + 宽 resource 即普通全局规则。
- `cmd:` 仍为前缀语义：`cmd:foo* == cmd:foo`；任意命令写 `cmd:*`；
  `cmd:**` 永不命中。
- 原因：多套权限来源导致“配置了不生效/两处各判一次/默认安全集不可见”。
- 证据：内部审计记录（不随公开包提供）。

## 2026-11-17 — media / ignore_files / mode-only 收口

- 类型：changed / migration
- `tools.media.media_exts` 统一为 `media_exts + media_exts_mode`：
  `extend`（默认集 + 声明）/ `replace`（仅声明）；旧 `media_exts_extend` /
  `media_exts_replace` 删除，不再读取。
- `tools.file.ignore_files` 统一为 `ignore_files + ignore_files_mode`：
  `extend`（默认 `.gitignore`/`.deeparcheignore` + 声明）/ `replace`（仅声明）；
  `replace` + 空数组 = 空集，不回落默认集。
- 所有 `*_mode` 集合字段遵循同一组合语义；旧 `*_extend` / `*_replace`
  写入 fail-visible，不做迁移。
- 证据：内部审计记录（不随公开包提供）。

## 2026-11-13 — 快照启动边界

- 类型：added
- 新增当前键：`max_files`、`max_total_bytes`、`stage_timeout_s`、`on_failure`。
- 历史行为：快照曾可能在启动期因大仓库/超时失败而阻塞主流程。
- 新行为：快照是辅助能力，默认 `skip` 降级；`fail` 才中止启动。
- 原因：启动可靠性优先；大型工作区保护改为用户显式配置。

## 2026-11-04 — `/config init` 命令面移除

- 类型：removed / migration
- 旧入口：`/config init`。
- 新入口：`deeparche --init`（同一 `init_config()` 与同一资产目录）。
- 迁移：旧命令可见报错并给用法；不静默落到“显示当前配置”。
- 证据：内部审计记录（不随公开包提供）。

## 2026-10-21 — 缓存主动保活

- 类型：added
- 新增：`[cache] keepalive/ttl_s/interval_ratio/window_s/budget_ratio/...`。
- 旧行为：无主动保活，只有供应商/网关自身 TTL。
- 默认：`keepalive = "off"`；`smart` 需 `ttl_s`。
- 原因：上游块淘汰不在客户端解决范围；保活需成本止损。

## 2026-10-19 — 多项默认值与语义校准

- 类型：changed
- `[agents.*]/[agents.code] persistent` 默认 `true`（可续接；仅父会话可续接）。
- `[subagent] max_concurrent/max_total/wait_timeout/wait_timeout_ms` 默认 0（不限）。
- `[subagent] allow_nested/allow_model_change` 默认 `true`（申请仍需实例参数）。
- `[compaction]`：
  - `economy_min_tokens` 默认 `0`（旧硬编码 400 曾让小步增量长期不压缩）。
  - `max_consecutive_compactions` 默认 `0`（旧硬编码 2 会造成永久停压）。
  - `pinned_user_tokens` 语义为 `0 = 不限`（旧语义 `0 = 不 pin` 已反转）。
  - `pinned_window_frac` 允许 `0 = 不限`（旧值 0 曾非法）。
- `[tools.goal] auto_continue` 默认 `false`（改手动唤醒）。
- MCP `timeout` 默认 30 → 60；`tool_timeout` 默认 300 → 1800。
- 原因：避免隐含魔术值、避免默认限制能力、避免自动推进烧预算。

## 2026-10-16 — 压缩/提示词/注入配置面

- 类型：added / changed
- 新增 `[compaction] economy_min_tokens/pinned_user_*/tail_window_frac/...`。
- 新增 `[prompts].inject_messages`（键集单源 `INJECT_MESSAGE_KEYS`）。
- 旧状态：多项策略硬编码在代码内，用户看不到也改不了。
- 迁移：旧硬编码行为改为显式配置；不写时使用单源默认。
- 新 `[model_calls]` 语义：`provider/model` 缺省成对继承当前会话，
  不再只继承供应商而落到供应商默认模型。

## 2026-10-11 — goal pack 配置面

- 类型：added / changed
- 新增 `[tools.goal] max_rounds/max_cost/max_no_progress/on_restart/inject/...`。
- 旧状态：目标态曾落在工作区级 `<work_dir>/.deeparche/goal.json`。
- 新状态：会话级 `<sessions_dir>/<sid>.state/goal.json`；工作区级不再读取。
- 迁移：旧工作区目标文件不迁移；按新会话重设目标。

## 2026-10-06 — 单一示例根与统一资产定位

- 类型：migration / renamed
- 旧布局：仓库根与包内示例并存；`/config init` 与 `config_info` 各自维护资产清单。
- 新布局：`code/deeparche/examples/` 单一示例根；`examples/config/` 为当前配置模板；
  `product/assets/example_assets.py` 为唯一资产目录。
- 迁移：`init`、`config_info`、守卫共用同一资产集；改配置设计只改资产。
- 证据：2026-10-06 配置来源与示例根收口。

## 2026-10-03 — 配置来源统一

- 类型：removed / migration
- 旧读取源：`%APPDATA%\deeparche`、`~/.config/deeparche`（0.8.0 已删除）。
- 旧项目仓库级：`./deeparche.toml` + `./.env`（2026-10-03 移除）。
- 当前来源：本地级 `./.deeparche/` 或用户级 `~/.deeparche/`；首个“有配置”的层胜出。
- 迁移：仓库级/旧平台配置不再读取；用户需移动到当前来源层。
- 原因：多来源合并导致“读到的小文件遮蔽全局配置”闭环。
- 证据：2026-10-03 配置来源统一；README/示例同步。

## 2026-10-02 — 工作区信任、模型变体与定价匹配

- 类型：added / removed
- 新增 `[workspace."<绝对路径>"]` 键控信任清单（`name/alias/pinned`）。
- 旧 `[workspace] roots` 键废除；不读取、不迁移。
- 新增 `[models."<模型>"] inherits/name/aliases` 变体机制。
- 新增 `[[cost.match]]`（glob/regex/prefix）与 provider `model_map` 精确 profile 绑定。
- 原因：数组清单会被本地层整替；相对路径信任不安全；定价匹配需有序规则。

## 2026-09-25 — headers 占位符统一渲染

- 类型：changed
- 旧行为：`[providers.<id>.headers]` 仅 `${ENV}` 插值。
- 新行为：`${ENV}` 与 `{占位符}` 单串混合；每请求渲染；未知占位符显式报错。
- 迁移：会话亲和 header 必须使用 `{affinity_key}`，不要用每请求变化的 `{uuid}`。
- 证据：2026-09-25；`docs/extending.md` 占位符表。

## 2026-09-24 — 会话 WAL 与 SystemModelCall 接线

- 类型：added / changed
- 新增 `[session] wal_fsync/journal_reasoning/wal_max_bytes`。
- 旧行为：成本/未完成单元可能只在内存；kill 后不可完整对账。
- 新行为：step 成本写 WAL；回合末 fsync；轮转归档不删账。
- 新增 `[model_calls.reviewer]`（仅未命中 ask 进入）、`[model_calls.title]`（自动命名）、
  `[model_calls.summarize]`（压缩摘要）。
- 旧入口：`[prompts].summary_prompt`、`[approval.reviewer]` 等分散配置。
- 迁移：旧键删除/不读取；摘要模板唯一真源为 `[model_calls.summarize].prompt`，
  智能体级用 `agent.toml [behavior].summary_prompt`。
- 证据：2026-09-23/24；0.45.9 删除旧键。

## 2026-09-21 — code_index 配置面

- 类型：added
- 新增 `[tools.code_index] base_url/model/api_key/...`。
- 旧行为：无内置代码索引；仅 repo_map AST。
- 迁移：未配置时工具仍注册但 index/query 可见报错；凭证只从环境变量读。
- 证据：2026-09-21 code_index 配置面。

## 2026-09-19 — 供应商切换整链重建

- 类型：changed
- 旧行为：运行期 `/provider`/`/model` 切换可能只重建主连接。
- 新行为：整链重建；备连接按各自 `default_model` 重建，与主重复者剔除。
- 迁移：`fallback_providers` 配置不变；链对象身份保持。
- 证据：2026-09-19 供应商切换整链重建。

## 2026-09-18 — 供应商故障转移与沙箱失败策略

- 类型：added / changed
- 新增 `[agent].fallback_providers`（主供应商建立期失败时按序切换）。
- 新增 `[sandbox] failure = "raise" | "fallback"`。
- 旧行为：故障转移不可配；沙箱失败策略分散。
- 迁移：默认不启用故障转移；沙箱默认行为按面保持（CLI 可见降级，服务面 fail fast）。
- 证据：2026-09-18 供应商故障转移与沙箱策略。

## 2026-09-15 — MCP 配置与运行验证

- 类型：added / changed
- 新增 `[mcp] lazy_threshold/auto_reconnect/reconnect_backoff_max`。
- 新增 `[[mcp.servers]]` 的 `environment/timeout/tool_timeout/tool_permissions`。
- 旧状态：MCP 全局表头缺失，取消注释可能落进上一张表；无 lazy/重连。
- 迁移：`url` 与 `command` 互斥且必居其一；远程 header `${ENV}` 启动插值。
- 证据：2026-09-15。

## 2026-09-13 — doom-loop 与崩溃回收

- 类型：added
- 新增 `[agent] doom_loop_warn_threshold/doom_loop_force_end_threshold/...`。
- 新增 `[agent] recycle_max_per_turn`（未送达请求的回收-重发上限）。
- 旧行为：doom-loop 阈值硬编码；请求拒绝后不能自动回收未送达工具结果。
- 迁移：默认值与内核单源一致；0 分别表示禁用检测/禁用回收。

## 2026-08-26 — 权限从 `[safety]` 迁移

- 类型：removed / migration
- 旧配置：`[safety]`、profile 级权限、`default_level`。
- 新配置：独立 `permissions.toml`；策略与规则在来源层同目录。
- 迁移：`[safety]` 整段无效；写了会显式告警；权限统一在 permissions.toml。
- 后续：2026-11-18 进一步收敛为单一 `[permissions].rules`（见上）。
- 证据：2026-08-26 权限重构。

## 2026-08-16 — 发现机制、hooks、采样与持久子代理

- 类型：added / changed
- 新增 `[agents] directories/instructions_files` 显式声明与 `extend/replace`。
- 新增 `[hooks] paths`、`[agent] hooks`。
- 新增采样覆盖 `temperature/top_p/stop/...`、`[agent] persistent`。
- 旧行为：目录仅隐式锚定；hook/采样部分字段不可配。
- 迁移：默认锚定保留；裸 `cwd/agents` 和 `cwd/skills` 默认不扫，需显式声明。

## 2026-08-03 — 内置工具与管理命令

- 类型：added / removed
- 新增 `recall/todo/webfetch` 工具与 `subagent*` 管理工具族。
- 旧命令：`/plan`、`/plan-approve`、`/plan-cancel`。
- 移除：计划命令改为 agents/plan 预设形态；旧 `--auto-title` 改为
  `[model_calls.title]`。
- 迁移：旧命令/旧 flag 不再可用；完整命令清单以 `/help` 为准。

## 2026-08-01 — 协议模态能力实测记录

- 类型：evidence
- `compatible`：图片/音频/视频全支持。
- `responses`：仅图片；音频/视频 400 拒绝。
- `claude`：仅图片；音频/视频被静默忽略，必须门控。
- 影响：`[models.*].modalities` 与协议能力表取交集，避免内容无声丢失。

## 更早历史（保留事实，不迁移）

- `0.8.0`：删除 `%APPDATA%\deeparche` 与 `~/.config/deeparche` 读取源。
- `0.7.2`：压缩阈值改为真实 usage 占比判定。
- 旧 `[profiles]` / `[global]` / `[runtime]` / `[safety]`：均为已移除层。
- 旧 `permissions.local.toml`：不再读取；仅启动可见提示。
- 旧 `builtin_deny` / `command_deny_policy`：已并入单一规则模型。
- 旧 `prompt_mode = "system|user"` / `auto`：已删除；identity 固定 system。
- 旧 `[agent]` 模型参数（thinking/output/context）：迁移到 `[models.*]`。
- 旧 `[tools]` flat 键（如 `websearch_provider`）：迁移到 `[tools.<tool>]`。
- 旧 `[approval.reviewer]`：迁移到 `[model_calls.reviewer]`。
- 旧全局 `[prompts].summary_prompt`：迁移到 `[model_calls.summarize].prompt`。
- 旧 `[workspace] roots`：由 `[workspace."<绝对路径>"]` 键控清单替代。
- 旧 `build` 子代理名：改为 `code`；不做别名兼容。
- 旧快照 `MAX_FILE_SIZE` 类常量：改由 `[snapshot].max_file_size` 控制；默认 0=不限。
- 旧快照小阈值示例（2MB 级）：历史建议；当前建议不设限或显式 50MB。
- 旧定价“美元价”预设仅作历史参考；当前示例为人民币官方价。
- 旧 MCP 默认 `timeout=30` / `tool_timeout=300`；当前 60 / 1800。
- 旧 goal 工作区级 `goal.json`：不读取、不迁移。

## 早期日期补录（按日期）

- `2026-08-02`：WSL Docker 26.1.5 下验证沙箱容器执行、资源限制、网络禁用与宿主隔离；
  沙箱 `mode=auto` 的强隔离路径由此有实测证据。
- `2026-08-05`：`[subagent].wait_timeout` 从硬编码改为配置；当时默认 0（无限）以
  避免后台长任务被回合收口误杀。
- `2026-08-14`：`capability_guard` 能力分级（read/write/network/execute）接线；
  默认 write 拒绝 execute 级工具并启动告警。
- `2026-08-17`：repo_map 多语言推荐 MCP 外挂；npm 候选（opencode-codebase-index、
  @wrongstack/codebase-index-mcp、codebase-memory-mcp/gitnexus）在当日实测。
- `2026-08-18`：子代理 mode 语义（primary/subagent/all）、`persistent=true` 默认、
  同步执行也上浮审批、`wait_timeout_ms` 定稿；`[agents.code]` 采用 setdefault
  覆盖语义；子代理 `model` 死字段修复。
- `2026-08-19`：成本 `spec.id` 工厂（mimo/deepseek）接入；`loop_messages` 支持
  `/agent` 切换运行期更新；子代理审批/管理工具族阶段4；`model` 覆盖与
  `tool_allowlist` 告警语义补齐；`wait_timeout_ms` 默认 0。
- `2026-09-01` / `2026-10-01`：时变定价示例曾用具体日期区间演示 `from/to`；
  当前模板改用 `YYYY-MM-DD` 占位，避免把示例日期误当当前事实。
- `2026-09-10`：`providers.<id>.headers` 配置面落地；权限/工具注册告警语义更新；
  子代理管理工具对模型可见。
- `2026-09-11`：时变定价 v2（`overrides` 条件覆盖：time/days/dates/from-to）。
- `2026-09-14`：请求被拒后的“回收未送达工具结果并重发”机制落地
  （`recycle_max_per_turn` 后续配置化）。
- `2026-10-10`：MCP `environment` 文档化：显式给 stdio 子进程传令牌/代理/缓存目录。
- `2026-10-14`：reviewer 判别型后端落地：TypeSafe `/v1/systemone`、
  三通道（Jev/Laya/自托管）与 `uncertain_band`。
- `2026-10-17`：MiMo 2.6 全模态系列 1M 上下文标定；压缩“回合判据不感知 kind”
  按 YAGNI 保留，若将来需要只在产品层加 `counts_as_round_boundary`。
