"""工具风险行（单源）——ToolDef 元数据 → 人可读风险描述。

**同一份**用于两处：CLI 审批弹窗的"风险"行、reviewer 的输入。
来源是工具**声明**的元数据（`read_only` / `writes_local` / `network_access` /
`executes_code` / `risk_level`）——不是启发式推断，也不是让模型猜。

为什么必须给 reviewer 看（2026-10-03 用户实测）：reviewer 只在"未命中规则的灰区"
被调用，它原本只拿到 工具名 + 参数摘要 + 系统判定原因 ⇒ **无从判断"这是只读还是
破坏性"**，于是按本能保守拒绝——`file_read ..`（只读、低危）被拒，用户无法判断
reviewer 到底可不可用。把工具自己声明的风险事实交给它，判断才可预期、可解释。

分层：产品层（展示与审批共用；平台 `core` 只提供元数据字段，不提供文案）。
"""

from __future__ import annotations

from typing import Any

# （元数据字段, 展示标签）——顺序即展示顺序（与 CLI 弹窗历史一致）
_FLAGS: tuple[tuple[str, str], ...] = (
    ("read_only", "只读"),
    ("writes_local", "写本地"),
    ("network_access", "网络"),
    ("executes_code", "执行代码"),
)


def risk_line(tool_def: Any) -> str:
    """风险行（如 `low | 只读`）；`tool_def is None` ⇒ 空串。

    空串语义 = "未知"——调用方原样展示/渲染，**不编造**等级或能力。
    """
    if tool_def is None:
        return ""
    flags = [label for attr, label in _FLAGS if getattr(tool_def, attr, False)]
    level = str(getattr(tool_def, "risk_level", "") or "")
    return level + (f" | {'/'.join(flags)}" if flags else "")
