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

## Development

本文件面向安装用户，不包含仓库级开发流程。源码检出、测试矩阵、静态检查、
架构说明与发行流程见仓库根 `README.md` 与 `ARCHITECTURE.md`；仓库级全量回归为
193 个测试套件 + 21 个检查脚本 = 214 项。
