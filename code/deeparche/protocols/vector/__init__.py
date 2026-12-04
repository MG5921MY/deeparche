"""deeparche.protocols.vector —— **向量模型协议**接入（只做协议）。

边界见 `deeparche.protocols` 的收纳规则：本包只含**协议适配**（传输 / 认证 /
请求响应契约 / 错误语义），**不含**调用方的业务（切片策略、索引落盘、维度校验策略）。

（向量模型属**非 LLM 模型协议** —— 无自回归生成、无流式、无对话角色
⇒ 按收纳规则进 `protocols/`，**不进** `llm/`。）

公共面：
    EmbeddingClient / EmbeddingResult / VectorError
"""

from deeparche.protocols.vector.client import (
    EmbeddingClient,
    EmbeddingResult,
    VectorError,
)

__all__ = ["EmbeddingClient", "EmbeddingResult", "VectorError"]
