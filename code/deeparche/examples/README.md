# DeepArche 示例（单一示例根）

全部示例收在本目录，按**读者**二分——每份资产独立可读/可直接用：

- **`config/`（用户配置示例）**：CLI 用户的配置模板——`deeparche config init` 的**生成源**，
  也是 `config_info` 工具回答"想要某功能该怎么配"时查的**同一份资产**
  （改配置设计只改这份资产，生成与说明书自动跟随）。
  - `*.example.toml` = 完整当前字段/默认值/语义（复制即用）。
  - `HISTORY.md` = 唯一配置历史时间线（只读查阅；不复制、不用于当前配置）。
- **`dev/`（开发示例）**：教学 quickstart，按**平台/产品**两组组织——
  - **`platform/`（零约定）**：直接使用平台的通用能力（core/llm/orch/builtin）——
    所有路径/策略显式传入，不读取任何 `.deeparche` 约定、不 import 产品层。
    用这组示例学习"如何用平台构建你自己的 AgentLoop/编排"。
  - **`product/`（吃约定）**：我们的 CLI/harness 层（`deeparche.product`）——
    配置两级发现、会话落盘、命令注册、子代理接线等约定在此注入；
    渠道/宿主公共 PyAPI 是 `deeparche.product.harness`（HarnessService/
    SessionRef）。用这组示例学习"第一个消费者如何组合平台"。

## config/ —— 用户可用配置示例（复制即用）

| 资产 | 用途 | 怎么用 |
|---|---|---|
| `config/deeparche.example.toml` | 主配置全量参考（供应商/模型/安全/子代理/提示词；顶部含"最小可用"注释块） | `deeparche config init` 缺省生成 `<配置层>/deeparche.toml`；或手动复制 |
| `config/permissions.example.toml` | 权限实例模板（审批开关/规则/已验证配方） | `deeparche config init` 缺省生成 `<配置层>/permissions.toml` |
| `config/agent.example.toml` | 智能体预设**全字段注释版**（agents 开发示例） | 复制到 `agents/<名>/agent.toml`（同目录可放 `system.md`）；`config init` 不生成 agent 类别 |
| `config/tool.example.toml` | 工具 manifest **字段参考**（entry/tools/prefix/config_requires 等；非可运行 pack） | 阅读/复制字段；完整可运行 pack 见 `product/tools/packs/code_index/`；`config init` 不生成 tool 类别 |
| `config/channel.example.toml` | 渠道 manifest **字段参考**（reference-only；`enabled=false`，entry/tools 注释） | 复制到 `.deeparche/channels/example_channel/channel.toml`；启用前补 `entry`/`tools`；`config init` 不生成 channel 类别 |
| `config/HISTORY.md` | 配置历史/迁移/旧键时间线（**只读**） | 查阅历史；不复制、不参与 `config init`，不作为当前配置 |

> 全部资产共用本目录（`product/assets/example_assets.py` 定位器**单源**）：
> `deeparche config init`（生成）、`config_info` 工具（说明书）、守卫（同源机械断言）。
> **工具包入口契约**示例：`dev/platform/quickstart_tool_simple.py`（零依赖）与
> `dev/product/quickstart_tool_product.py`（依赖产品公共面）；`tool.example.toml`
> 是字段参考；可直接复制运行的完整产品 pack（manifest + entry）见
> `product/tools/packs/code_index/`（复制后需在 `[tools] paths` 声明）。

## dev/ —— 开发示例（Quickstarts）

| 示例 | 组 | 内容 | 运行 |
|---|---|---|---|
| `dev/platform/quickstart_kernel.py` | 平台 | 内核六件事逐步组装：LLM 客户端 / 工具注册 / 上下文（缓存友好）/ 安全策略 / 钩子 / 压缩（含无 Key Mock 全链路） | `python code/deeparche/examples/dev/platform/quickstart_kernel.py` |
| `dev/platform/quickstart_core_kb.py` | 平台 | core-only 闭环小应用：build_adapter 接入真实模型 / 自定义工具 / 事件消费 / Hook trace（含 MockLLM） | `python code/deeparche/examples/dev/platform/quickstart_core_kb.py "问题"` |
| `dev/platform/quickstart_orchestrator.py` | 平台 | `build_agent` 显式装配（零约定——路径/策略显式传入）+ 会话保存/恢复 + 成本跟踪；无 API_KEY 时 Mock 全链路 | `python code/deeparche/examples/dev/platform/quickstart_orchestrator.py` |
| `dev/platform/quickstart_tool_simple.py` | 平台 | 零依赖自定义工具：装饰器/命令式双路径 + 用户包 `register` entry 契约 | `python code/deeparche/examples/dev/platform/quickstart_tool_simple.py` |
| `dev/product/quickstart_agent.py` | 产品 | `deeparche.Agent` 门面 5 行跑起来（与 CLI 同构装配与回合编排；按实际 provider key 判断，无 key 退出） | `python code/deeparche/examples/dev/product/quickstart_agent.py` |
| `dev/product/quickstart_headless.py` | 产品 | **无头前端（非 CLI）**：ProductRuntime 服务面——零 ANSI/prompt_toolkit，多前端同构范式 | `python code/deeparche/examples/dev/product/quickstart_headless.py` |
| `dev/product/quickstart_harness.py` | 产品 | **渠道/宿主控制器**：`product.harness` 公共面——HarnessService/SessionRef 生命周期（create/open/resume）+ turn.run/on_event + command.execute + session.close（无 Key Mock-safe，临时工作区） | `python code/deeparche/examples/dev/product/quickstart_harness.py` |
| `dev/product/quickstart_api.py` | 产品 | **自定义前端（手工装配）**：公共面装配 + SessionRuntime 回合/事件 + product.api 命令桥（含自定义命令）——深度定制范式（无配置时 Mock；有配置无实际 key 明确退出） | `python code/deeparche/examples/dev/product/quickstart_api.py` |
| `dev/product/quickstart_resume.py` | 产品 | 两段式续接最小配方：保存 → `SessionRuntime.open(session_id)` → 继续对话（含成本恢复；恢复原语内部使用 `rebuild_context_for_resume`） | `python code/deeparche/examples/dev/product/quickstart_resume.py` |
| `dev/product/quickstart_subagent.py` | 产品 | 配置驱动子代理：同步/后台执行 + 审批恒上浮 + 生命周期管理工具集；无 provider/key 明确退出 | `python code/deeparche/examples/dev/product/quickstart_subagent.py` |
| `dev/product/quickstart_tool_product.py` | 产品 | 依赖产品公共面的自定义工具（会话路径单源）+ 用户包 `register` entry 契约 | `python code/deeparche/examples/dev/product/quickstart_tool_product.py` |

## 运行前提

- 依赖安装：`uv sync`（项目根）——quickstart 直接使用已安装的 `deeparche` 包
  （脚本不内置 `sys.path` 兜底）。
- 开发环境未安装包时，可显式指定源码根：
  `PYTHONPATH=<repo>/code python code/deeparche/examples/dev/...`
  （这是开发者显式选择，不是脚本兼容层）。
- 命令均在**仓库根**执行（`python code/deeparche/examples/...`）。
- 配置：`deeparche config init`（在生效配置层生成 `deeparche.toml` +
  `permissions.toml`——模板即 `config/` 资产（含字段参考））；设置供应商 API Key 环境变量
- 示例在工作目录下运行（产品组配置发现基于 `os.getcwd()`——建议在项目根或配置目录运行）
- `dev/platform/` 组示例零约定：不依赖 `.deeparche/deeparche.toml`、不 import 产品层
  （显式传参；无 Key 的 Mock-safe 示例不联网）
- `quickstart_orchestrator.py` 无 `API_KEY` 时 Mock；`quickstart_headless.py` /
  `quickstart_harness.py` 无 Key 时 Mock（临时工作区，不读真实 `.deeparche`）；
  `quickstart_api.py` 无配置时 Mock，有配置但无实际 provider key 时明确退出；
  `quickstart_agent.py` / `quickstart_subagent.py` 需真实配置/API Key

## 平台/产品速查

```
平台（零约定）:
  core    内核（上下文/工具/循环/权限/后台/沙箱/压缩——仅标准库）
  llm     协议（compatible/responses/claude 三协议 + 媒体门控 + 成本）
  orch    通用编排（bootstrap 显式装配/会话/回合/子代理/审批规则/service 契约）
  builtin 通用工具（文件/shell/任务/抓取/代码地图/MCP/Skills——目录显式）

产品（吃约定——第一个消费者）:
  product.api       服务契约（ProductRuntime/命令装配——**服务/前端用这一层**）
  product.harness   **唯一渠道/CLI 公共 PyAPI**（HarnessService/SessionRef）
  product.host      低层运行时宿主（**内部**）
  product.process   进程组合根/auth/channel tools（**内部**）
  product.channels  渠道适配（渠道开发契约）
  product.orch      产品编排（config/assembly/agents/actions/approval/checkpoint/
                    revert——**内部**，第三方经 product 公共面）
  product.cli       展示（prompt_toolkit + ANSI——唯一受支持展示层）
  product.tools     工具接线（内部——第三方经 product.register_product_tools）

公共面 = `deeparche.product`（服务/嵌入面：装配/配置/工具/Agent）
       + `deeparche.product.api`（ProductRuntime 服务契约）
       + `deeparche.product.harness`（渠道/CLI 控制面：HarnessService/SessionRef）
（分级见 code/deeparche/CONTRACT.md §产品·harness；
  产品示例只用公共面；平台示例直接使用 core/llm/orch/builtin，不 import 产品层）。
```

完整架构说明见 `code/deeparche/ARCHITECTURE.md`；
第三方接入（服务/WebUI/批处理）见 `code/deeparche/docs/integration.md`；
扩展点（工具包/hooks/预设/权限/命令/Skills/MCP）见 `code/deeparche/docs/extending.md`。
