"""deeparche.protocols.decision —— 判别型模型协议接入（**只做协议**）。

边界见 `deeparche.protocols` 的收纳规则：本包只含**协议适配**（传输 / 认证 /
请求响应契约 / 错误语义），**不含**产品专属映射（state 构造、阈值、决策映射、审计）。

公共面：
    DecisionClient / DecisionResult / DecisionError / load_sdk
"""

from deeparche.protocols.decision.client import (
    DecisionClient,
    DecisionError,
    DecisionResult,
    load_sdk,
)

__all__ = ["DecisionClient", "DecisionError", "DecisionResult", "load_sdk"]
