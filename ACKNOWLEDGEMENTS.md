# 致谢

DeepArche 是独立项目。本文件列出的参考项目、协议与平台，仅表示本项目在**设计思想与工程经验**上的参考来源，不代表：

- 代码复制或派生关系；
- 合作关系、官方背书或维护者认可；
- 对参考项目任何形式的承诺。

本项目中的错误、缺陷与设计取舍由本项目自行承担。

## 参考项目

| 项目 | 官方链接 | 许可证 | 参考方向 | 简短说明 |
|---|---|---|---|---|
| Reasonix | <https://github.com/esengine/DeepSeek-Reasonix> | MIT | DeepSeek 原生终端 agent；前缀缓存与上下文稳定 | 仅作为历史致谢与历史实现样本。项目已归档、不再更新，不作为当前稳定设计参考；当前设计不以其为权威依据。 |
| Kilo Code | <https://github.com/Kilo-Org/kilocode> | MIT | Provider、上下文 / 指令装载、快照、工具注册与权限 | 参考其多 provider 组织方式、上下文与指令的分层装载、快照与回滚、工具注册与权限规则等设计取向。 |
| MiniMax Code | <https://github.com/MiniMax-AI/minimax-code> | MIT | fork 前缀快照、settled prefix、fork 操作事务与失败补偿 | 参考其 conversation fork 的 boundary/prefix 语义、未配对工具调用的 settled prefix 处理，以及 ForkOperationManifest/stage/compensation 的失败恢复设计；仅设计参考，未复制代码。 |
| MiMo-Code | <https://github.com/XiaomiMiMo/MiMo-Code> | MIT | 终端 agent、检查点、memory / compaction、事件与工具语义 | 参考其终端交互、检查点、持久记忆与压缩策略，以及事件和工具调用的语义边界。 |
| DeepSeek Harness (DSH) | <https://github.com/deepseek-ai/deepseek-harness> | MIT | 错误码单源、不变量、插件化与工程结构 | 参考其错误码单一来源、关键不变量的表达方式，以及插件化架构与工程组织经验。 |
| OpenCode | <https://github.com/anomalyco/opencode> | MIT | recall 工具、工具输出与会话语义 | 参考其记忆 / recall 检索、工具输出截断与会话语义等设计。 |
| Aider | <https://github.com/Aider-AI/aider> | Apache-2.0 | Repo Map、tree-sitter 查询、相似行编辑策略 | 参考其 Repo Map 与 tree-sitter grammar/查询做法，以及相似行匹配的设计取舍；其中 tags.scm 来源标注 Apache-2.0，分发时保留相应 NOTICE/许可证义务。 |
| Codex | <https://github.com/openai/codex> | Apache-2.0 | 沙盒策略、权限调用层、Responses/推理透传、压缩缓存 | 参考其 SandboxPolicy、permission-in-call-layer、responses wire_api/ReasoningEffort 透传，以及 compact 的 preserve cache 取向。 |
| OpenAI Agents SDK | <https://github.com/openai/openai-agents-python> | MIT | Agent as tool、ModelSettings、DockerSandbox | 参考其 Agent.as_tool / Runner.run 嵌套、ModelSettings 参数组织与 DockerSandbox 隔离语义；仅设计参考。 |
| smolagents | <https://github.com/huggingface/smolagents> | Apache-2.0 | managed agents、最大迭代、DockerExecutor | 参考其 managed_agents 子代理共识、AgentMaxIterationsError 语义与 DockerExecutor 的隔离实现。 |
| OpenHands | <https://github.com/OpenHands/OpenHands> | MIT | 时间戳/墙钟展示防护 | 参考其“禁止无时区字符串当墙钟”的展示教训。 |
| QwenPaw | <https://github.com/agentscope-ai/QwenPaw> | Apache-2.0 | 媒体剥离、临时文件路径、输出上限 | 参考其 memory 层媒体剥离、临时文件路径设计与默认 10MB 输出上限。 |
| Cline | <https://github.com/cline/cline> | Apache-2.0 | hard loop 阈值 | 参考其连续相同工具调用 hard=5 的循环检测阈值。 |
| Zoo-Code | <https://github.com/Zoo-Code-Org/Zoo-Code> | Apache-2.0 | 编辑匹配策略对照 | 作为文件编辑相似匹配方案的对照参考，避免“看起来成功”的模糊编辑。 |

## 协议与平台参考

以下仅作为协议与平台行为说明，不声称代码来源；具体规范以各平台官方文档为准：

- Model Context Protocol (MCP)：<https://modelcontextprotocol.io/>
- OpenAI API（Compatible / Responses）：<https://platform.openai.com/docs/>
- Anthropic / Claude API：<https://docs.anthropic.com/>

## 第三方代码与依赖

运行与发行涉及的第三方依赖及许可证见 [`docs/第三方依赖与许可证.md`](docs/第三方依赖与许可证.md)。

本致谢**不替代**任何许可证或 NOTICE 文件；具体授权、义务与限制以依赖自身的许可证为准。

## 链接核对与许可证

- 核对日期：2026-12-19（新增 Aider / Codex / OpenAI Agents SDK / smolagents / OpenHands / QwenPaw / Cline / Zoo-Code；许可证按本地参考仓库 LICENSE 读取）。
- 核对方式：基于项目 README / LICENSE / package 元数据与公开索引核对；未在本环境完成 live HTTP 请求（shell HTTP 检查返回 000）。
- 现有条目许可证：Reasonix / Kilo / MiniMax / MiMo / DSH 已按本地 LICENSE 核对；OpenCode 本地无独立参考快照，按上游公开仓库及本地 fork 版权声明记 MIT。
- 公开仓库地址、项目状态、许可证与归档状态可能变化；公开发布前应再次核对官方链接与项目状态。
- Apache-2.0 项目若实际复用代码、grammar 或 query 资产，分发时应保留对应 NOTICE/许可证文本；本表不替代许可证原文。
