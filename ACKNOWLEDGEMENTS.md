# 致谢

DeepArche 是独立项目。本文件列出的参考项目、协议与平台，仅表示本项目在**设计思想与工程经验**上的参考来源，不代表：

- 代码复制或派生关系；
- 合作关系、官方背书或维护者认可；
- 对参考项目任何形式的承诺。

本项目中的错误、缺陷与设计取舍由本项目自行承担。

## 参考项目

| 项目 | 官方链接 | 参考方向 | 简短说明 |
|---|---|---|---|
| Reasonix | <https://github.com/esengine/DeepSeek-Reasonix> | DeepSeek 原生终端 agent；前缀缓存与上下文稳定 | 仅作为历史致谢与历史实现样本。项目已归档、不再更新，不作为当前稳定设计参考；当前设计不以其为权威依据。 |
| Kilo Code | <https://github.com/Kilo-Org/kilocode> | Provider、上下文 / 指令装载、快照、工具注册与权限 | 参考其多 provider 组织方式、上下文与指令的分层装载、快照与回滚、工具注册与权限规则等设计取向。 |
| MiniMax Code | <https://github.com/MiniMax-AI/minimax-code> | fork 前缀快照、settled prefix、fork 操作事务与失败补偿 | 参考其 conversation fork 的 boundary/prefix 语义、未配对工具调用的 settled prefix 处理，以及 ForkOperationManifest/stage/compensation 的失败恢复设计；仅设计参考，未复制代码。 |
| MiMo-Code | <https://github.com/XiaomiMiMo/MiMo-Code> | 终端 agent、检查点、memory / compaction、事件与工具语义 | 参考其终端交互、检查点、持久记忆与压缩策略，以及事件和工具调用的语义边界。 |
| DeepSeek Harness (DSH) | <https://github.com/deepseek-ai/deepseek-harness> | 错误码单源、不变量、插件化与工程结构 | 参考其错误码单一来源、关键不变量的表达方式，以及插件化架构与工程组织经验。 |
| OpenCode | <https://github.com/anomalyco/opencode> | recall 工具、工具输出与会话语义 | 参考其记忆 / recall 检索、工具输出截断与会话语义等设计。 |

## 协议与平台参考

以下仅作为协议与平台行为说明，不声称代码来源；具体规范以各平台官方文档为准：

- Model Context Protocol (MCP)：<https://modelcontextprotocol.io/>
- OpenAI API（Compatible / Responses）：<https://platform.openai.com/docs/>
- Anthropic / Claude API：<https://docs.anthropic.com/>

## 第三方代码与依赖

运行与发行涉及的第三方依赖及许可证见 [`docs/第三方依赖与许可证.md`](docs/第三方依赖与许可证.md)。

本致谢**不替代**任何许可证或 NOTICE 文件；具体授权、义务与限制以依赖自身的许可证为准。

## 链接核对

- 核对日期：2026-12-13（MiniMax Code 条目补充核对于本地参考仓库的 README / LICENSE；其余条目沿用 2026-11-17 核对）。
- 核对方式：基于项目 README / package 元数据与公开索引核对；未在本环境完成 live HTTP 请求（shell HTTP 检查返回 000）。
- 公开仓库地址、项目状态与归档状态可能变化；公开发布前应再次核对官方链接与项目状态。
