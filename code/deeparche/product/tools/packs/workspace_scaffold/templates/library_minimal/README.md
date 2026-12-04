# DeepArche 工作区（library 模式）

本目录由 deeparche 的 `workspace_scaffold` 工具生成——一个可直接改的最小骨架。

## 快速开始

```bash
pip install -r requirements.txt                          # 安装依赖（或用已装 deeparche 的环境）
cp .deeparche/.env.example .deeparche/.env               # 填入 DEEPSEEK_API_KEY（勿提交 .env）
python main_agent.py "你好，介绍一下自己"   # 产品服务面最小环
python main_orch.py  "列出当前目录文件"     # 编排层最小样例
```

> **配置落在 `.deeparche/`**（配置来源层）——`deeparche.toml` / `.env` 放在**项目根不会被读取**
> （来源唯一：只读 `.deeparche/` 那一层，见 `docs/extending.md` 与 `config_info(topic="deeparche")`）。

## 文件

| 文件 | 说明 |
|------|------|
| `main_agent.py` | 产品服务面最小环（`ProductRuntime`——会话/命令/成本一体化） |
| `main_orch.py` | 编排层最小样例（`build_agent`——看清每一步接了什么） |
| `.deeparche/deeparche.toml` | 工作区配置（provider/model——最小；**来源层**） |
| `.deeparche/.env.example` | 环境变量样例（仅键名） |
| `requirements.txt` | 依赖 |

## 说明书（唯一正文源）

DeepArche 说明书 `MANUAL.md` 随安装包分发，位于：

```
<python site-packages>/deeparche/product/tools/packs/workspace_scaffold/MANUAL.md
```

（也可再次调用 `workspace_scaffold` 工具，从返回结果中看到完整路径。）

## 下一步

- **扩展契约（唯一权威）**：`docs/extending.md`（随安装包分发）——工具包 / hooks /
  智能体预设 / Skills / MCP 的代码级约定与**注册生效时机**（写盘 ≠ 立即生效）；
  模型侧可用 `config_info(topic="extend")` 直接查（同一份文档，机械派生）。
- 加自己的工具：`[tools] paths = ["tools/<名>/tool.toml"]`（显式声明）
- 多角色预设：`.deeparche/agents/<名>/agent.toml` + `/agent` 切换
- 服务化接入：`from deeparche.product.api import ProductRuntime`
- 深度定制（源码随项目）：用 `workspace_scaffold(mode="vendor")` 重新生成
