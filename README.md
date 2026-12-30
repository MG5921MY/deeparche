# DeepArche

简体中文 | [English](README.en.md)

教学级 AI Agent Harness——**平台/产品两层架构**：用最小完整内核，把 Agent 的必要职责收敛为 **Context、Tools、Loop** 三个原语。

```text
Harness = Context Manager + Tool Registry + Agent Loop
Agent   = Harness + LLM
```

> 当前为 **0.x developer preview**：开发期，API、配置与事件格式不承诺跨版本兼容。
> 官方公开仓库：https://github.com/MG5921MY/deeparche
> 许可证：Apache-2.0（见仓库根 `LICENSE`）

## 版本与发布

本仓库是 DeepArche 的官方公开仓库；代码、文档与发行记录均以本仓库为准。
版本由 Git tag / GitHub Release 表示；本文不固定描述当前版本号。
PyPI 发布状态以 [PyPI 项目页](https://pypi.org/project/deeparche/) 为准；安装版本以该页和 Git tag 为准。

## 安装

通过 pip 安装，不指定版本号（安装当前最新发布版本）：

```bash
# 安装产品（产品门面 / 官方 CLI；依赖并自动安装匹配版本的底座）
pip install deeparche

# 仅安装底座（零约定 harness：core / llm / orch / builtin）
pip install deeparche-platform
```

- `deeparche`：产品包（`product/*` + 官方 CLI / 产品门面）；安装时会带上匹配版本的 `deeparche-platform` 底座。
- `deeparche-platform`：零约定底座（`core` / `llm` / `orch` / `builtin`），供自研 harness、嵌入或教学直接使用，不含产品层。
- 命令不写版本号，避免每次发布都需要更新 README；具体发行版本以 PyPI 项目页和 Git tag 为准。

## 界面预览

![DeepArche CLI 启动预览](docs/public/assets/cli-startup.png)

## 不是什么

- 不是通用 Agent 框架竞争产品（不做 LangChain / PydanticAI 方向的平台化竞争）。
- 不是 Agent 市场或 Agent 托管平台。
- 不是 Graph / Workflow 架构；流程策略属于 Loop 的外层编排。
- 不是向量数据库内核；代码索引与检索属于 Tool。
- 不是完整 WebUI 产品；当前正式展示面是 CLI，历史展示层实现已归档且不随发行包提供。

## 设计哲学

> 认识世界给方法，改造世界是留白。

认识世界，提供理解环境、探索问题和解决问题的方法。

改造世界，保留自主探索、选择路径和创造可能性的空间。

DeepArche 希望构建的不是一个预先规定所有行为的 Agent，而是一个提供必要能力、明确边界，同时为 Agent 保留自主性的 Harness。

## 平台 / 产品架构

```text
平台（零约定——通用 Agent 构件）
  core      内核：上下文 / 工具 / 循环 / 权限 / 压缩 / 沙箱 / 后台
    → llm   协议：OpenAI Compatible / OpenAI Responses / Claude 适配
    → orch  通用编排：装配 / 会话 / 回合 / 恢复 / 子代理 / 事件日志 / 投影
    + builtin 通用工具：文件 / shell / 常驻进程 / 代码地图 / 抓取 / MCP / Skills

产品（吃约定——第一个 harness）
  product   产品编排（配置 / 装配 / agents / 审批 / 快照回滚）
            → api 服务契约 → cli 展示 / tools 工具接线 / channels 渠道契约
```

依赖方向单向：

```text
core → llm → orch / builtin → product
```

- **平台**不读取任何用户目录、不发现配置、不带产品约定；所有路径与策略由调用方显式传入。
- **产品**注入约定（两级配置、AGENTS、记忆、权限、快照回滚），是平台的第一个消费者。
- 依赖方向由静态守卫机械检查；平台层不得反向依赖产品层。

## 能力概览

- **三协议 LLM 适配**：OpenAI Compatible / OpenAI Responses / Claude，流式与非流式，供应商自定义请求头。
- **统一工具契约**：`name + description + schema + fn`；内置文件、shell、常驻进程、代码地图、抓取等工具，并支持 MCP、Skills 与自定义工具。
- **单一事件时间线**：上下文只由事件重放投影；展示层只读消费，不形成第二内容源。
- **缓存友好上下文**：system 会话装配一次，工具面与请求投影分离，尽量保持前缀稳定。
- **审批与安全**：审批端口、权限规则闭包、沙箱、审计；审批缺失时 fail-closed。
- **会话与恢复**：会话持久化、恢复、检查点与逐轮回滚。
- **只读会话视图**：`HarnessService.session.read(SessionRef)` 返回
  `SessionReadHandle`（`read_only`）——同进程共享 `HarnessHost` 已打开 runtime
  复用 observer attachment（`live=True`），运行中 child/仅 feed 来源经 Host
  feed 注册表命中 feed-live `(live=True, runtime_attached=False)`，否则
  durable（`live=False`，WAL 只读已提交视图，不构造 runtime/工具/lease、不
  写盘）；三档能力沿用两布尔字段；`HarnessHost` 公开导出为进程级共享只读
  入口（同进程显式共享，不新增全局单例/不枚举/不跨 root/不授权/无跨进程
  IPC/HTTP）；runtime-only 读返回 `read_only_live_unavailable`（feed-live 带
  `feed_only=True`），mutation 统一 `read_only`；child 启动即注册 live feed
  与最小 durable meta/index（status=running；结束/取消/失败/异常注销且不
  伪造 completed）；子代理 parent/child 按 id 只读且不影响 writer/lease。
- **实时事件流 `event.follow` / `LiveEvent`**：`event.follow(handle, *,
  after_live_seq=0, include_ephemeral=True) -> Iterator[LiveEvent]`（仅
  live 句柄；durable 报 `read_only_live_unavailable`）；冻结 DTO
  `LiveEvent(ephemeral, live_seq, kind, payload, event|durable_anchor_seq)`，
  durable 附原 `EventEnvelope`（EventLog seq 不变），ephemeral 实时事件
  （`text_delta`/`reasoning_delta`/`tool_progress`/`approval_*`/`turn_status`/
  `queue_state` 等）带 `durable_anchor_seq` 且不落盘；有界 ring/订阅队列，
  游标过期/缺口/慢消费 ⇒ `resync_required`，generation 切换 ⇒
  `stale_generation`，慢订阅不阻塞 writer；`event.stream` 保持原样。
  能力矩阵/跨进程限制/示例见 `code/deeparche/CONTRACT.md` 与
  `code/deeparche/README.md`。
- **工具状态只读访问**：`HarnessService.state.list/read/watch(SessionReadHandle |
  SessionRef)` 只读工具持久化的会话 `.state/`（`StateRecord`/
  `StateNamespacePage`/`StateWatch`）——`list`/`watch` 只给元数据、`read` 返回
  完整 data；无 write/delete，不写 EventLog/模型上下文、不自动推送 UI。
  `watch` 由进程级共享 `StateWatchHub` 提供：每进程一个轮询线程（不是每订阅
  一个），订阅 key 是会话 `.state/` 目录（`work_dir` 不是 key），同进程多个
  service 共享、同 `work_dir` 多进程各自 Hub、只经文件系统感知变化；每订阅
  独立 baseline；默认 `poll_interval_s=0.5`，保护线
  `max_subscriptions=8192` / `max_sessions=1024`，
  `[state_watch]` 只读用户级 `~/.deeparche/deeparche.toml`（本地级同名节不
  生效）。`read` 是最新值而非 revision 快照；watch 合并中间写、无
  replay/cursor；`next()` 同步阻塞，单 Hub 线程每 tick 逐会话串行 scan。
  live handle 的 list/read/watch 复用 observer/attachment/generation 校验
  （closed/伪造/失效 fail-visible）；watch 绑定 handle/ref 生命周期，
  handle close/generation 变化/session 删除移动即对该订阅可见失败并停止
  （不自动 rebind，兄弟订阅继续）。SSE/多标签/异步适配由 WebUI 负责，
  上游不提供渠道协议。与 `session.state`（会话运行态/索引投影）区分。
- **展示与渠道边界**：API 拥有业务语义；Channel 只负责发现与启动；Display 负责具体 UI / transport。
- **产品门面**：CLI 与 `Agent` 门面复用同一装配链与回合编排。

完整功能清单、模块树、命令 / 工具 / 配置接入点见 **[docs/feature_tree.html](docs/feature_tree.html)**。该文件是生成物，由 [`code/deeparche/scripts/gen_feature_tree.py`](code/deeparche/scripts/gen_feature_tree.py) 生成，不要手改；完整功能以生成物为准。

原始理论长文：[Markdown](docs/理论起点/md/Agent%20框架的极简理论.md) / [自包含 HTML](docs/理论起点/html/Agent%20框架的极简理论.html)。

## 3 分钟源码快速开始

```powershell
# 从公开仓库获取源码，或使用当前检出目录：
uv sync

# 配置：在生效配置层生成 deeparche.toml + permissions.toml
uv run python -m deeparche.product.cli.main config init

# 设置供应商环境变量（示例：DEEPSEEK_API_KEY / MIMO_API_KEY）
# 完整配置参考：code/deeparche/examples/config/deeparche.example.toml

# 启动交互式 CLI
uv run python -m deeparche.product.cli.main

# 或单任务模式
uv run python -m deeparche.product.cli.main --task "分析当前目录结构"
```

```python
# 5 行嵌入（Agent 门面——与 CLI 同构）
from deeparche import Agent

with Agent() as agent:
    print(agent.run("分析当前目录结构"))
```

> PyPI 发布状态以 [PyPI 项目页](https://pypi.org/project/deeparche/) 为准；也可从源码运行。包内安装说明见 [`code/deeparche/README.md`](code/deeparche/README.md)。

> **发布渠道**：版本通过 Git tag / GitHub Release 与 PyPI 表示；以 PyPI 项目页为准。
> 详见 [`RELEASE_POLICY.md`](RELEASE_POLICY.md)。

## 文档导航

| 文档 | 内容 |
|---|---|
| [`docs/feature_tree.html`](docs/feature_tree.html) | **完整能力清单（生成物，不手改）**：分层依赖、模块树、命令 / 工具 / 参数 / 配置键 / 公开 API 接入点 |
| [`docs/public/README.md`](docs/public/README.md) | 公开文档索引 |
| [`docs/public/architecture.md`](docs/public/architecture.md) | 分层职责、依赖方向、EventLog / Context / Tool / Loop、CLI / API / Channel / Display 边界 |
| [`docs/public/theory.md`](docs/public/theory.md) | Harness 理论、上下文投影、工具调用状态机、回合事务、审批、协议适配、测试分级 |
| [`docs/public/constraints.md`](docs/public/constraints.md) | 供应商 / 缓存 / 模态 / 请求体约束（带观测日期与变化声明） |
| [`docs/public/tradeoffs.md`](docs/public/tradeoffs.md) | 关键设计取舍与代价 |
| [`code/deeparche/ARCHITECTURE.md`](code/deeparche/ARCHITECTURE.md) | 架构与功能实现树（机器生成区 + 手工说明） |
| [`code/deeparche/CONTRACT.md`](code/deeparche/CONTRACT.md) | 公共契约清单（稳定 / 实验 / 内部三级） |
| [`docs/协议规范/README.md`](docs/协议规范/README.md) | 协议规范与实测阅读索引（防误读） |
| [`code/deeparche/examples/`](code/deeparche/examples/) | 示例单一根：配置示例与平台 / 产品开发示例 |
| [`CONTRIBUTING.md`](CONTRIBUTING.md) | 环境、测试（`--public`）、代码风格与提交约定 |
| [`SECURITY.md`](SECURITY.md) | 漏洞报告渠道、支持版本与发布安全边界 |
| [`CODE_OF_CONDUCT.md`](CODE_OF_CONDUCT.md) | 社区行为规范与处理方式 |
| [`ACKNOWLEDGEMENTS.md`](ACKNOWLEDGEMENTS.md) | 设计参考致谢、协议 / 平台参考与第三方依赖边界 |
| [`docs/理论起点/`](docs/理论起点/) | 原始理论长文（Markdown / 自包含 HTML） |

## 社区与贡献

- 贡献流程、环境与测试：[CONTRIBUTING.md](CONTRIBUTING.md)
- 漏洞报告：[SECURITY.md](SECURITY.md)（不要在公开 issue 披露）
- 社区行为规范：[CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)
- 设计参考与致谢：[ACKNOWLEDGEMENTS.md](ACKNOWLEDGEMENTS.md)

## 验证

```powershell
# 全量回归（测试套件 + 检查脚本；任一失败退出码非零）
uv run python code/deeparche/scripts/run_all_tests.py --concurrency 6
```

测试分级、发布守卫与当前基线以运行器报告和 `code/deeparche/README.md` 为准。

## 开发状态与许可证

- **状态**：0.x developer preview；开发期采用“零兼容”策略，旧路径直接删除，不维护双实现。
- **许可证**：Apache License 2.0，见 [`LICENSE`](LICENSE)。
- **发行**：版本通过 Git tag / GitHub Release 与 PyPI 表示；以 PyPI 项目页为准，详见 [`RELEASE_POLICY.md`](RELEASE_POLICY.md)。
