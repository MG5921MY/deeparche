# DeepArche 公开文档

这里是 DeepArche 的公开文档入口。**代码是唯一真源**；本目录解释分层、理论、边界与取舍，不复制代码实现。

完整功能清单（模块树、命令 / 工具 / 参数 / 配置键 / 公开 API 接入点）见
[`../feature_tree.html`](../feature_tree.html)。该文件是生成物，由
[`../../code/deeparche/scripts/gen_feature_tree.py`](../../code/deeparche/scripts/gen_feature_tree.py)
生成，不要手改；完整功能以生成物为准。

## 版本与发布

本仓库是 DeepArche 的官方公开仓库；代码、文档与发行记录均以本仓库为准。
版本由 Git tag / GitHub Release 表示；本文不固定描述当前版本号。
PyPI 发布状态以 [PyPI 项目页](https://pypi.org/project/deeparche/) 为准；安装版本以该页和 Git tag 为准。

## 文档索引

| 文档 | 回答的问题 |
|---|---|
| [architecture.md](architecture.md) | 系统分几层？依赖方向是什么？EventLog / Context / Tool / Loop 与 CLI / API / Channel / Display 的边界在哪里？ |
| [theory.md](theory.md) | 为什么是 Harness = Context Manager + Tool Registry + Agent Loop？上下文投影、工具调用、回合事务、审批、协议适配如何协同？ |
| [原始理论长文（Markdown）](../理论起点/md/Agent%20框架的极简理论.md) | 更完整的原始理论叙述；[自包含 HTML 版](../理论起点/html/Agent%20框架的极简理论.html) 为无外部字体 / CDN 依赖的排版版本。 |
| [constraints.md](constraints.md) | 工具面、请求体、Claude / OpenAI / DeepSeek / MiMo 缓存与模态支持有哪些现实约束？哪些结论只是带日期的观测快照？ |
| [tradeoffs.md](tradeoffs.md) | 为什么选择单一时间线、缓存优先、平台零约定、统一协议、渠道平级、开发期零兼容？代价是什么？ |

## 社区与贡献

- [贡献指南](../../CONTRIBUTING.md)
- [安全策略](../../SECURITY.md)
- [社区行为规范](../../CODE_OF_CONDUCT.md)
- [设计参考与致谢](../../ACKNOWLEDGEMENTS.md)

## 建议阅读路径

```text
第一次了解：
  ../../README.md
  → architecture.md
  → theory.md
  → 原始理论长文（../理论起点/）

想接展示层 / 渠道：
  architecture.md（API / Channel / Display 边界）
  → theory.md（回合、审批、恢复）
  → tradeoffs.md（渠道平级 vs 单一业务真源）

想接模型 / 排查缓存与模态：
  constraints.md
  → theory.md（上下文投影与协议适配）

想评估设计：
  theory.md
  → tradeoffs.md
```

## 公共边界

- 本目录只保留可公开的分层说明、理论归纳、带日期的观测结论与设计取舍。
- 不包含内部任务管理、审阅记录、私有工具链、内网地址或个人绝对路径。
- 内部可追溯记录不随公开文档发布；公开文档保留抽象版本、行为与决策理由。
- 供应商行为、缓存命中、模态支持都是**时间快照**；厂商可能变化，使用前应以当前端点、模型与实测为准。
- 代码与文档冲突时，以当前代码和测试为唯一真源。
