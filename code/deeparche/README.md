# DeepArche

A modular AI agent framework with cache-friendly design and multi-protocol LLM support.

**平台/产品两层架构**（S3 2026-09-12）：平台零约定（通用 agents 开发）；产品吃约定
（我们自己的 harness/CLI 是平台的第一个消费者）。版本以 Git tag / GitHub Release
或 `deeparche.__version__` 为准。

> 本文件随 wheel 发行，面向安装用户：安装、CLI/Agent/平台/内核用法、配置与示例索引。
> 仓库架构、开发、测试与发行流程见仓库根 `README.md`。

## Architecture

```
平台（零约定）: core（内核：上下文/工具/循环/权限/沙箱/压缩）
                → llm（协议：compatible/responses/claude + 媒体门控 + 成本）
                → orch（通用编排：bootstrap 显式装配/会话/回合/子代理/审批规则/
                         service headless 契约/供应商/model_config）
                + builtin（通用工具：file/shell/process/repo_map/todo/webfetch/MCP/
                           Skills——目录显式传入）

产品（吃约定）: product（产品编排 config 两级/assembly/agents/actions/approval/
                checkpoint/revert/instructions → api 服务契约 → cli 展示 /
                feishu 通知工具（渠道已归档）→ tools 接线）
```

依赖方向单向：`core → llm → orch/builtin → product`；平台不得出现 `.deeparche`
字面量、不得 import product（守卫 `scripts/check_dependencies.py` 全绿，白名单为空）。

## Installation

```bash
# 当前为 0.x developer preview；PyPI 发布状态以 PyPI 项目页为准。
# 源码安装（从公开仓库获取源码后）：
uv sync
```

> 发行包与版本说明以 GitHub Releases / tag 为准。源码开发、测试与发行流程见仓库根
> `README.md`；包内不含仓库级测试与发行脚本。

**License**：Apache-2.0（见仓库根 `LICENSE`）。
**公开入口**：官方公开仓库 https://github.com/MG5921MY/deeparche；版本以 Git tag /
GitHub Release 表示。

## Quick Start

### 产品路线（CLI / Agent 门面——约定路径）

```bash
# 启动 CLI（安装后 console_scripts；源码目录用 python -m deeparche.product.cli.main）
deeparche                              # 供应商/模型在 deeparche.toml 配置（会话内 /provider /model 切换）
deeparche --task "分析当前目录结构"
```

```python
from deeparche import Agent   # 与 CLI 同构：同一装配链与回合编排
with Agent() as agent:
    print(agent.run("用三句话介绍当前项目的目录结构"))
```

### 平台路线（零约定——显式装配）

```python
from deeparche.orch import build_agent   # 所有路径/策略显式传入

components = build_agent(
    api_key="sk-...", base_url="https://api.example.com/v1", model="gpt-4",
    work_dir=".",
    register_tools=lambda reg: register_generic_tools(reg, "."),
    watched_files=["./AGENTS.md"],            # 监视哪些文件由调用方决定
    safety_checker=my_checker,                 # 权限策略由调用方注入
)
for event in components.loop.run_stream("Hello!"):
    if event.type == "text":
        print(event.delta, end="")
```

### 内核直连（完全控制）

```python
from deeparche.llm.adapter import ProtocolAdapter, ThinkingConfig
from deeparche.llm.client import LLMClient
from deeparche.core.context import ContextManager
from deeparche.core.tools import ToolRegistry
from deeparche.core.loop import AgentLoop

adapter = ProtocolAdapter(protocol="compatible", base_url="https://api.example.com/v1",
                          api_key="your-api-key", model="gpt-4",
                          thinking=ThinkingConfig(enabled=True))
loop = AgentLoop(llm=LLMClient(adapter),
                 context=ContextManager(system_message="You are a helpful assistant."),
                 tools=ToolRegistry())
for event in loop.run_stream("Hello!"):
    if event.type == "text":
        print(event.delta, end="")
```

### 只读会话视图（跨进程 durable / 同进程 live observer）

`deeparche.product.harness.HarnessService.session.read(SessionRef)` 返回
`SessionReadHandle`（`mode="read_only"`，无 writer lease/owner/attachment）：

```python
from deeparche.product.harness import (
    HarnessService, SessionReadHandle, SessionRef,
)

service = HarnessService(work_dir)
child = service.session.read(SessionRef(work_dir, child_session_id, 0))
assert isinstance(child, SessionReadHandle)
state = service.session.state(child)
assert state.info.agent_kind == "subagent"
cursor = service.event.since(child, 0, limit=500).next_cursor
delta = service.event.since(child, cursor, limit=500)
```

- **Layer A durable（`live=False`）**：Host 未打开该会话时不自动构造 runtime、
  不加载工具/模型、不 acquire writer lease、不写盘；`session.state(child).runtime`
  为 `None`。支持 `session.state/show` 与 `event.snapshot/history/since/detail`；
  runtime-only 读返回 `read_only_live_unavailable`（details 含 `method` /
  `live` / `runtime_attached`，不伪造 queue/in_flight/approvals），mutation
  统一 `read_only`，`session.get(read_handle)` 为 `read_only_unsupported`。
- **Layer B live observer（`live=True`）**：Host 已打开该会话时复用现有
  `observer` attachment（不新增 runtime/工具/模型装配），支持同一组只读
  Harness API；mutation/controller-only 统一 `read_only`，
  `session.close(read_handle)` 只释放自身 observer。
- **跨进程限制**：SQLite 经 WAL 只读连接读取已提交事务（writer 活跃/未提交
  不阻塞不可见；提交后增量轮询可见；不持/不抢 lease；writer 崩溃未提交 WAL
  帧不可见）；File 后端只读不写盘且不自动重建缺失索引；reader 每次按需
  打开/关闭只读 journal，无跨调用状态；保留返回的 cursor 即可在中断
  （`session_corrupt`）/重连（新 `HarnessService`/新句柄）后无重无漏续读。
  不新增 activity persistence/schema，不引入 Host daemon/IPC/第二 runtime/
  第二真源；不承诺跨进程 live 运行态或实时快照一致。
- **子代理**：子会话与普通 session 同一入口（按 child id 读取），
  `state.info` 给出 `agent_kind="subagent"` / `parent_session_id` /
  `root_session_id` / `depth`；读取 parent/child 不影响各自 writer/lease。
  完整能力矩阵与契约见 `CONTRACT.md` §产品·harness 与
  `docs/integration.md`。

### 工具状态只读访问（`service.state`）

`service.session.state` 是会话运行态/索引投影；工具自持的 `.state/` 数据
走 `service.state`（只读，无 write/delete）：

```python
from deeparche.product.harness import HarnessService, SessionRef

service = HarnessService(work_dir)
reader = service.session.read(SessionRef(work_dir, session_id, 0))
page = service.state.list(reader)           # MetadataView（元数据）
todo = service.state.read(reader, "todo")   # StateRecord（完整 data）

with service.state.watch(reader) as watch:  # snapshot → updated/deleted
    for change in watch:
        ...
```

- `list`/`watch` 只给元数据（`data=None`），`read` 返回完整 data；
  `revision` 是文件字节 sha256。
- 不打开 runtime/lease、不写盘、不写 EventLog/模型上下文、不自动推送 UI；
  watch 由**进程级共享 `StateWatchHub`** 提供：每进程一个轮询线程（不是每
  订阅一个），每 tick 每个会话只 scan 一次；订阅 key 是会话 `.state/` 目录
  （`work_dir` 不是 key），同进程多个 service 共享，同 `work_dir` 多进程
  各自 Hub、只经文件系统感知变化。每订阅独立 baseline；无订阅者停止轮询，
  `close()` 只退订。默认 `poll_interval_s=0.5`，保护线
  `max_subscriptions=8192` / `max_sessions=1024`；`[state_watch]` 只读
  用户级 `~/.deeparche/deeparche.toml`（`work_dir` 本地同名节不生效）。
- `.state` 的写入仍归工具自己；Harness 不解释 todo/goal 业务字段。
  缺会话/缺状态/损坏分别 fail-visible `session_not_found` /
  `state_not_found` / `state_corrupt`，错误不回传文件路径。
- `read` 是调用时刻最新记录（`revision` 仅 sha256 变更坐标），不是
  `snapshot@revision` 历史读取；watch 按 namespace 合并中间写、无
  replay/cursor，断线/重启须重新 `list`/`read` 建快照后重新订阅。
- live handle 的 `list/read/watch` 复用 observer/attachment/generation
  校验（closed/伪造/失效 fail-visible）；watch 绑定创建时 handle/ref
  生命周期，handle close/generation 变化/session 删除移动 ⇒ 该订阅可见
  失败并停止，不自动 rebind，兄弟订阅继续。
- `next(timeout)` 同步阻塞；单 Hub 线程每 tick 逐会话串行 scan（慢会话会
  推迟后续会话，不是并行隔离）。SSE/多标签/异步适配归 WebUI，上游不
  提供渠道协议、不自动推送。

### 会话关闭与删除（Windows）

`ProductRuntime.close()` / `session.close(handle)` 依次收口：会话可写
writer journal（SessionScope owner）→ 只读 display journal → SessionStore。
writer journal 关闭后，Windows 上 `session.db` 不再被 SQLite 连接占用，
可以安全删除会话目录。

```python
rt.close()                          # 或 service.session.close(handle)
service.session.delete(session_ref) # 仍被 Host 打开的会话 → session_busy
```

- 删除前必须先关闭 runtime/handle；`session.delete` 对仍打开的会话返回
  `session_busy`，不会强删。
- 删除失败可见：`busy`（WinError 32/5，目录保留）/ `missing`（目标不存在，
  含重复 delete）/ `io-error`（其他 OSError 或旁路产物残留），对应
  `SqliteSessionStore.delete` 返回 `False` + `RuntimeWarning`；
  `session.delete` 进一步映射为 `session_delete_failed`，不谎报成功。
- WebUI/宿主的 `_close_state` 与 UI 重试是下游加固，不是根因修复；根因
  （打开态 writer journal 未释放）已在会话生命周期中修复。

## 教学示例（`examples/`——单一示例根：config 配置示例 + dev 开发示例）

| 示例 | 组 | 内容 |
|---|---|---|
| `examples/config/` | 配置 | 用户可用配置示例（`config init` 模板源 = `config_info` 说明书同源）：`deeparche.example.toml` / `permissions.example.toml` / `agent.example.toml` |
| `examples/dev/platform/quickstart_kernel.py` | 平台 | 内核六件事逐步组装（含无 Key Mock 全链路） |
| `examples/dev/platform/quickstart_core_kb.py` | 平台 | core-only 闭环小应用（自定义工具 + 事件消费 + Hook trace） |
| `examples/dev/platform/quickstart_orchestrator.py` | 平台 | `build_agent` 显式装配 + 会话保存/恢复 + 成本跟踪 |
| `examples/dev/product/quickstart_agent.py` | 产品 | `deeparche.Agent` 门面 5 行跑起来 |
| `examples/dev/product/quickstart_api.py` | 产品 | 公共面装配 + `SessionRuntime` 回合/事件 + `product.api` 命令桥（含自定义命令；第三方展示接入范式） |
| `examples/dev/product/quickstart_resume.py` | 产品 | 两段式会话续接最小配方（含成本/checkpoint 恢复） |
| `examples/dev/product/quickstart_subagent.py` | 产品 | 配置驱动子代理（同步/后台 + 审批恒上浮 + 生命周期工具） |

详见 `examples/README.md`。

## Docs

- `ARCHITECTURE.md` —— 架构与分层（平台/产品边界）
- `CONTRACT.md` —— 公共契约清单（稳定/实验/内部三级）
- `docs/integration.md` —— **第三方接入指南**（ProductRuntime：服务/WebUI/批处理）
- `docs/extending.md` —— **扩展点指南**（工具包/hooks/预设/权限/命令/Skills/MCP）

## Configuration（产品两级来源——全部锚定、无向上扫描）

| 层 | toml / .env 位置 | 用途 |
|----|-----------------|------|
| 本地级 | `./.deeparche/deeparche.toml` + `./.deeparche/.env` | 个人覆盖（不入库） |
| 用户级 | `~/.deeparche/`（Windows：`%USERPROFILE%\.deeparche\`） | 全局兜底 |

**来源唯一**（2026-10-03）：两级中**首个"有配置"的层**即工作区，读与写都只指向它——
不合并、不覆盖、低层键不渗入。项目**仓库级**（`./deeparche.toml` + `./.env`）已移除。
来源层 `.env` 里已配置的键优先于系统环境变量；未覆盖的键才回落系统环境。
派生定制（二次开发零改代码）：`DACH_CONFIG_FILE`（toml 文件名）/
`DACH_LOCAL_DIR`（本地级目录名）环境变量覆盖。

**默认工作区启动偏好**：当前生效配置源可写 `[workspace] default = "<绝对路径>"`。
统一走 `load_config(cwd, env=effective, missing="ignore")`：`effective` = 当前
source `.env` 覆盖 `os.environ`（纯读取，不写 `os.environ`、不调用 `load_env`）；
default 支持 `${VAR}`（解析后仍须为绝对路径）；local 存在时遮蔽 user（local
无 default ⇒ 保持 cwd，不偷读 user default）；无关字段缺失变量不告警，无关配置
错误 fail-visible。优先级：显式 `--work-dir` > 当前 source 的 default > cwd。
`default` 是绝对路径指针，不授予 trust（目标仍须
`[workspace."<绝对路径>"]` 登记或 `--allow-workdir`）；无效/不存在/未登记
fail-visible。`config init|auth`、`--help`、`--version` 与
`resolve_work_dir(None)` / `ProductRuntime(work_dir=None)` 不使用 default（仍为 cwd）。

**环境变量解析**：`load_config(work_dir, *, env=None, missing="warn")` 默认
`missing="warn"`（告警并保留原样；`error`/`ignore` 可选）；`env=None` 用
`os.environ`，传入 Mapping 时只读该映射。`read_env_values` 纯读取来源层 `.env`
（不写 `os.environ`），`load_env` 复用同一解析器。`headers` 子树延迟模板；
typed env 仅对 schema-aware 已知字段且 env-origin 字符串按 int/float/bool 解析
（字面量不做类型转换，字面类型错误仍 fail-visible）。`ResolvedConfig.provenance`
sidecar 记录 literal/env/mixed/missing/template/default（只记变量名，不返回值），
不进入 data/写盘/缓存。

**1 分钟快速配置**（auth 向导）：

```bash
python -m deeparche.product.cli.main config init --target local   # 生成缺失配置模板（不写 .env）
python -m deeparche.product.cli.main config auth --target local   # 写入 ./.deeparche/（默认·安全）
python -m deeparche.product.cli.main config auth --target user    # 写入 ~/.deeparche/（全局生效）
```

`--supervise` 的调参只来自配置（CLI 不再提供调参 flag）：

```toml
[supervisor]
timeout_s = 60.0
startup_grace_s = 120.0
max_restarts = 2
backoff_base_s = 0.5
```

完整参考见 `examples/config/deeparche.example.toml`（顶部含"最小可用"注释块）。

## Features

- **Multi-Protocol Support**: OpenAI Compatible, OpenAI Responses, Claude/Anthropic
- **Cache-Friendly Design**: 稳定 system 前缀；`{affinity_key}` 请求亲和；
  `request_extensions`；Prompt Cache TTL；可选 keepalive（默认 `off`）
- **Modular Architecture**: 平台/产品分层 + 严格依赖方向（守卫防漂移）
- **Tool System**: 通用工具（文件/shell/常驻进程/代码地图/任务/抓取）+ 自定义工具注册
  （`register_generic_tools` / `[tools] paths`）
- **Channels**: CLI 为当前受支持展示层；飞书入站渠道已归档，活动飞书面仅保留出站通知工具（`feishu_send` 等）
- **Subagents**: 独立上下文（同步/后台——配额/审批/生命周期管理工具）
- **MCP / Skills**: 服务器生命周期管理；技能发现与加载（目录显式）
- **Cost Tracking**: 逐轮与会话级成本（定价 v2——条件覆盖 + 成本快照）
- **Safety Policy**: permissions.toml 规则闭包（审批/拒绝/工作区外）+ 审计日志 + 沙箱
- **Hooks / Rollback**: 生命周期钩子；git 快照独立仓库 + 逐轮回滚/撤销

## CLI Usage

```bash
python -m deeparche.product.cli.main                  # 交互式会话
python -m deeparche.product.cli.main --exec "/provider"   # 启动即执行命令（与 /xxx 同源）
python -m deeparche.product.cli.main --exec "/verbose"
python -m deeparche.product.cli.main --session <id>            # 启动前恢复会话后进入 REPL
python -m deeparche.product.cli.main --session <id> --task "继续"  # 先恢复再跑任务
python -m deeparche.product.cli.main --help
```

### 从 0.50.10 旧 File 会话迁移到 SQLite

新版运行时只读取 `session.meta.json` + `session.db`，不会自动读取/迁移 0.50.10
的旧 File 会话目录；迁移是显式的一次性工具（不在启动路径自动执行）：

```bash
# 先 dry-run 查看将迁移/跳过/冲突/失败与字段推导（不写盘）
deeparche-migrate-sessions --workspace <workspace> --dry-run --json

# 确认后原地迁移（旧文件默认移入 .migration-backup/；--delete-old 显式删除）
# --workspace 自动处理 <workspace>/.deeparche/uploads/<sid> ->
# <sessions>/<sid>/attachments/uploads；旧 sibling <sid>.state ->
# <sessions>/<sid>/.state
deeparche-migrate-sessions --workspace <workspace> --json --report migration.json

# 高级入口（显式 sessions 目录；稳定模块面 `deeparche.product.migrations.session_storage`）：
# --sessions-dir 不猜工作区布局；旧 uploads 需显式 --uploads-dir（缺省报告未处理）
python -m deeparche.product.migrations.session_storage \
  --sessions-dir <workspace>/.deeparche/sessions \
  --uploads-dir <workspace>/.deeparche/uploads --dry-run --json
```

隔离目标/只读源基线：`--sessions-dir <src>` + `--output-dir <dst>`
（源目录保持只读，适合基准/预演；允许同父兄弟目录等源外任意路径，
与源相同或互相嵌套会被拒绝并列出 resolved 路径）。输出模式同样把旧
`<sid>.state` / workspace uploads 复制到目标会话目录内；`sessions/.locks`
永远不迁移/不复制。

## Development

本文件面向安装用户，不包含仓库级开发流程。源码检出、测试矩阵、静态检查、
架构说明与发行流程见仓库根 `README.md` 与 `ARCHITECTURE.md`；仓库级全量回归为
236 个测试套件 + 21 个检查脚本 = 257 项。
