"""系统通知标记（**单源**——2026-10-14 用户裁定）。

为什么需要（认知偏差修复）
--------------------------
工具面通知（能力变更 / 后台结果 / 热重载已应用 / 目标续跑）经 **user 通道**进入模型
上下文——这是**必要**的（模型必须知道工具面变了，否则可能继续用旧工具名）。但此前
它们是**裸文本**：

    MCP 已更新：−2（browser, windows-mcp）——需要时用 mcp_list / mcp_find 查看

⇒ 模型**无法区分**"系统通知"与"用户真实发言"，可能把它当成用户的要求去回应
（去 mcp_list 检查、或反问用户）——**认知偏差**（用户 2026-10-14 指出）。

⇒ 统一用 XML 标签包裹（与项目**既有**结构化信封 `<subagent_result>` 同族——
`core/subagent_result.py`；模型对该形态的边界识别最可靠）：

    <system_notice kind="mcp">
    MCP 已更新：−2（browser, windows-mcp）——需要时用 mcp_list / mcp_find 查看
    </system_notice>

为什么不做"独特渲染"：渲染层只按**文本**呈现（`is_notice` 仅用于分流诊断），
不需要第二套样式 ⇒ 无"隐含设计"、无 resume 复杂度（用户 2026-10-13 裁定）。

缓存安全
--------
标记只出现在**新增的 user 前缀文本**（消息尾部）——`system` 前缀零触碰。
"""

from __future__ import annotations

#: 标签名（**唯一**——注入/落盘/渲染分流共用）
TAG = "system_notice"

#: 已知 kind（文档/自检用；**不强制**——新来源可自行扩展并在此登记）
KINDS = ("skills", "mcp", "background", "hot_reload", "agent", "continuation")


def wrap(kind: str, text: str) -> str:
    """把一段通知文本包成**系统通知**（注入 / 落盘 / 展示**唯一入口**）。

    Args:
        kind: 来源类别（`skills` / `mcp` / `background` / `hot_reload` / `agent` /
            `continuation`……**能力面自持**：来源模块给自己的 kind）
        text: 通知正文（多行亦可）

    Returns:
        `<system_notice kind="…">\\n正文\\n</system_notice>`
    """
    return f'<{TAG} kind="{str(kind or "system")}">\n{str(text).strip()}\n</{TAG}>'


def unwrap(text: str) -> str:
    """剥掉 `<system_notice …>` 包裹，返回正文（**展示用**）。

    存储存的是**模型面向形态**（含包裹——模型据此区分"通知"与"用户发言"）；
    展示层据此剥壳，避免把原始标签打给用户。

    非通知形态 ⇒ **原样返回**（宁可不剥，也不隐藏内容）。
    """
    s = str(text or "")
    stripped = s.lstrip()
    if not stripped.startswith(f"<{TAG}"):
        return s
    head_end = stripped.find(">")
    tail = f"</{TAG}>"
    if head_end < 0:
        return s
    body = stripped[head_end + 1:]
    if body.rstrip().endswith(tail):
        body = body.rstrip()[: -len(tail)]
    return body.strip()


__all__ = ["TAG", "KINDS", "wrap", "unwrap"]
