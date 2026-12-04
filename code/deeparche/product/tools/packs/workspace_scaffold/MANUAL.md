# DeepArche 说明书（MANUAL）

> 本文件是 `workspace_scaffold` 工具的**唯一正文源**（随安装包分发；
> 生成的工作区 README 只放指针，不复制正文——避免双源漂移）。
> 适用对象：使用 DeepArche 搭项目的人与 LLM。

---

## 1. 这是什么

DeepArche 是一个 **Agent harness 底座**：

- **core + llm + orch + builtin** = 通用底座（零产品约定）——可生长出
  无限种产品 harness；
- 本仓库自带的 **product** = 底座上的**第一个产品 harness**——它证明底座
  可用，**不代表底座上限**。

`workspace_scaffold` 帮你快速准备一个"能跑起来"的项目骨架：

- `library`（默认）：你的项目 `import deeparche`（环境已装）——轻，升级
  随环境；
- `vendor`（显式）：把 deeparche 源码复制进你的项目——重，深度定制用。

它不是：内核重构、工作流引擎、大而全的 forge 产品。它是"脚手架 + 说明书"。

## 1.1 何时调用 / 不要调用

- **仅在**用户明确要求新建工作区，或已批准创建计划后调用；
- 用户说“怎么做”时先解释；用户明确说“帮我建”时才调用；
- **不要**用于配置问答、修改已有项目、添加单个工具/Skill，或只是讨论架构/方案；
- 副作用：写入 `path` / `name` 目录；默认不覆盖已存在目录；不安装依赖、
  不运行测试、不修改全局配置。

---

## 2. 三种形态（mode）

| mode | 生成物 | 适用 | 升级方式 |
|------|--------|------|----------|
| `library`（默认） | 最小骨架（README/配置/两个入口/依赖） | 绝大多数项目 | `pip install -U deeparche` |
| `vendor` | `vendor/deeparche/`（源码副本）+ `VENDOR_NOTES.md` | 需要改内核/深定制 | 重新生成或手工 diff 合并 |
| `docs_only` | 只生成 `README.md`（说明书指针） | 已有项目，只要一份"怎么用/怎么扩"的落点说明 | 重新生成 |

> `scaffold` 参数（可选）= 骨架细粒度，当前仅 `minimal`（最小可跑）；`mode` 与 `scaffold`
> 的组合会校验，非法组合**可见拒绝**（不静默降级）。

**vendor 复制范围**（约定子集——写清）：

```
vendor/deeparche/__init__.py
vendor/deeparche/{core,llm,orch,builtin,product}/     # 运行时代码
vendor/deeparche/deeparche.example.toml
vendor/deeparche/CONTRACT.md
排除：tests/ scripts/ examples/ docs/ .ruff_cache/ __pycache__/ *.pyc
```

vendor 风险：本地修改会与上游冲突；副本不参与 deeparche 自身的守卫/检查
（依赖检查、产物守卫以你的项目为准）。详见生成物 `VENDOR_NOTES.md`。

---

## 3. 契约面（能 import 什么）

**底座稳定面**（长期承诺，见 `CONTRACT.md`）：

```python
from deeparche.core.tools import ToolRegistry, ToolDef        # 工具/注册表
from deeparche.core.loop import AgentLoop                     # 主循环
from deeparche.core.context import ContextManager             # 上下文
from deeparche.llm.adapter import ProtocolAdapter, ThinkingConfig   # 协议适配
from deeparche.llm.client import LLMClient                    # LLM 客户端
from deeparche.orch.bootstrap import build_agent, BuildConfig, AgentComponents
from deeparche.orch.providers import load_providers, build_llm_client
from deeparche.builtin.file_tools import register_file_tools
from deeparche.builtin.shell_tool import register_shell_tool
```

**第一产品面**（服务化/前端接入）：

```python
from deeparche.product.api import ProductRuntime               # 服务面（推荐入口）
from deeparche.product.api import CommandContext, register_commands
```

**纪律**：产品/internal 模块（`deeparche.product.orch.*`、`product.tools.*`、
`product.cli.*`）不承诺——不要 import；底座内需要新能力时经契约扩展，
而不是绕内部（`CONTRACT.md` 有完整清单与守卫说明）。

---

## 4. 生成物说明（library + minimal）

```
deeparche_workspace/
├── README.md            # 快速开始 + 指针
├── .deeparche/
│   ├── deeparche.toml   # 工作区配置（provider/model——最小）**来源层**
│   └── .env.example     # 环境变量样例（仅键名；复制为 .deeparche/.env 填值）
├── requirements.txt     # deeparche 依赖
├── main_agent.py        # 产品服务面最小环（ProductRuntime）
└── main_orch.py         # 编排层最小样例（build_agent）
```

- **配置落在 `.deeparche/`（配置来源层）**——放项目根不会被读取（来源唯一：只读该层那一份）；
- 密钥只放环境变量（`.deeparche/.env` 不提交）——**不写真实密钥**；
- 依赖安装用 `pip install -r requirements.txt`——工具**不会**静默执行全局 pip；
- 两个入口都是**可改的实现样例**：先跑通，再按需替换。

---

## 5. 覆盖规则（硬规则）

```
默认（overwrite=false）：目标目录必须不存在，否则拒绝（可见原因：路径 + 为什么 + 怎么办）
显式（overwrite=true）：允许覆盖已存在目录——结果中警示「已覆盖」
```

- 覆盖只写**同名模板文件**（不清理其他文件、不做"智能合并"）；
- `name` 只允许纯目录名（字母/数字/`.`/`-`/`_`——不能含路径分隔符）；
- `path` 是父目录（须存在）；最终目录 = `path/name`；
- `path` 缺省 = 装配期 `work_dir`；相对 `path` 相对 `work_dir`；显式
  `path` 覆盖（绝对路径原样）。不再使用进程 cwd 作为默认基准。

---

## 6. 八条铁律与缓存（使用者也需要知道的）

项目铁律（完整版见仓库 `.tasks/ROADMAP.md` §零）：生产级别 / 教学标准 /
职责分离 / 高可维护 / 高可阅读 / 高性能 / **路径单一** / **语义一致**。

与缓存直接相关的三条（细节见协议规范 11/12）：

1. **system 字节稳定**：会话内 system 前缀不因运行期行为变化；
2. **tools schema 静态装配**：工具在装配期注册；运行期能力变化走
   视图/user 消息通道（MCP lazy、热重载、/agent 切换按产品语义）；
3. **变更要有缓存纪元说明**：新增/修改工具 name/description/parameters
   要以"发行说明中的一次缓存纪元"记录，此后字节稳定。

对你项目的影响：给项目加自定义工具（`[tools] paths`）应在**新会话**前
配置好；运行期热重载是产品语义（对 Anthropic 端点可能触发前缀缓存失效，
对 DeepSeek/MiMo 实测 tools 通常不参与缓存）。

---

## 7. 擅长 / 不擅长

**擅长**：

- 快速搭出可跑的 Agent/工作流骨架（library 一行生成）；
- 工具/hooks/预设/权限/Skills/MCP 等扩展点齐全（见 §8 索引）；
- 会话、压缩、崩溃回收、成本记账、子代理等生产机制内建；
- 教学：每层可单独使用（core 三件套 → orch 装配 → product 服务面）。

**不擅长 / 暂不承诺**：

- 不是工作流引擎（没有 DAG/调度器语义——编排用你自己的 Python）；
- 未做多租户/分布式；服务面是单进程库形态；
- 运行期动态工具 schema 变更的"缓存无感"——不承诺（见 §6）；
- 沙箱是"同进程同权限 + 可选 Docker"——强隔离请走 MCP/外部进程。

---

## 8. 下一步（扩展点索引——全文见 `docs/extending.md`）

| 想要 | 入口 |
|------|------|
| 加自己的工具 | `[tools] paths = ["tools/<名>/tool.toml"]`（显式声明） |
| 生命周期钩子 | `[hooks] paths = ["hooks/x.py:Hook"]` |
| 智能体预设（多角色） | `.deeparche/agents/<名>/agent.toml` + `/agent` 切换 |
| 权限/审批规则 | `permissions.toml`（approval 三态/规则） |
| 知识注入 | skills 目录（`SKILL.md`） |
| 外部工具进程 | `[mcp]` 服务器配置 |
| 服务化/前端 | `from deeparche.product.api import ProductRuntime`（见 `docs/integration.md`） |

生成骨架后：先跑 `main_agent.py` 验证链路，再按上表逐项扩展。
