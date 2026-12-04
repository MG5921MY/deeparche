# DeepArche 工作区（docs_only——仅说明与下一步）

本目录由 `workspace_scaffold(scaffold="docs_only")` 生成——**没有代码骨架**，
只放说明与下一步清单。

## 说明书（唯一正文源）

DeepArche 说明书 `MANUAL.md` 随安装包分发（本目录不复制正文——避免双源）：

```
<python site-packages>/deeparche/product/tools/packs/workspace_scaffold/MANUAL.md
```

也可以再次调用 `workspace_scaffold` 工具，从返回结果里看到完整路径。

## 下一步

1. 需要可跑的骨架 → `workspace_scaffold(scaffold="minimal")`（library 模式）；
2. 需要源码随项目 → `workspace_scaffold(mode="vendor")`；
3. 手工搭建 → 按 MANUAL 的"契约面"章节选 import，从 `ProductRuntime`
   （产品服务面）或 `build_agent`（编排层）起步。

## 扩展点速查（全文见安装包内 `docs/extending.md`）

| 想要 | 入口 |
|------|------|
| 加自己的工具 | `[tools] paths = ["tools/<名>/tool.toml"]` |
| 生命周期钩子 | `[hooks] paths = ["hooks/x.py:Hook"]` |
| 多角色预设 | `.deeparche/agents/<名>/agent.toml` + `/agent` |
| 权限/审批 | `permissions.toml` |
| 知识注入（Skills） | skills 目录（`SKILL.md`） |
| 外部工具进程 | `[mcp]` 服务器配置 |
| 服务化/前端 | `from deeparche.product.api import ProductRuntime` |
