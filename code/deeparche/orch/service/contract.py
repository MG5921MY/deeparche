"""
渲染安全契约（2026-08-05——api 层：展示层的不可信内容处理规则）。

理论来源（.tmp/参考项目 kilo/mimo）：渲染防护是**分层防御**而非统一净化层——
kilo：strip-ansi（终端注入）→ 截断（资源耗尽）→ OpenTUI 渲染器（格式注入）
→ VT 模拟器丢弃未知序列；mimo：DOMPurify（web）+ stripAnsi（TUI 工具输出）
+ 模型侧清洗。本模块定义 deeparche 的等价契约：

契约（强制）：
1. **事件内容一律视为不可信**——DisplayEvent 的 delta/tool_arguments/
   tool_result/reason/content 均可能含：终端转义序列（ANSI）、渲染器特殊
   字符（textual markup 的 [ ]）、超长文本。
2. **展示层按自身渲染器执行防护**：
   - CLI（ANSI 手工包裹）：内容原样输出（ANSI 包裹本身不解析内容——
     CLI 天然安全）；工具结果按 display_mode 截断预览。
   - TUI（textual markup）：任何不可信内容拼接进 markup 前必须
     `escape_markup()`（rich.markup.escape）——否则 `[` 类字符引发
     MarkupError 崩溃（历史事故：审批参数含 `[/]` 崩溃）。
3. **资源防护**：工具结果/模型文本展示前截断（CLI 预览行；TUI 预览 +
   total）——防超长输出刷屏/卡死（对齐 kilo collapse-tool-output）。
"""

from __future__ import annotations


def escape_markup(text: str) -> str:
    """转义 textual/rich markup 特殊字符（TUI 专用——CLI 不需要）。

    ⚠ **公开契约，暂无内部使用者**（A8 2026-10-16 审计标注）：由
    `deeparche/__init__.py` 显式导出、`CONTRACT.md` 列为稳定契约，但
    **TUI 尚未落地** ⇒ 仓库内无生产调用者。**不要删**（删即破坏公开面）。

    Args:
        text: 不可信内容（模型文本/工具参数/工具结果）

    Returns:
        转义后的安全文本（`[` → `\\[`——原样显示不解析）
    """
    if not text:
        return text
    # rich.markup.escape 语义：转义 [ 和 ]（避免解析为标签/闭合标签）
    # 延迟导入——仅 TUI 使用（CLI 不引入 rich 依赖路径）
    from rich.markup import escape
    return escape(text)


def truncate(text: str, max_chars: int = 3000, suffix: str = "... [已截断]") -> str:
    """文本截断（资源防护——防超长内容刷屏）。

    ⚠ **公开契约，暂无内部使用者**（A8 2026-10-16 审计标注——同
    `escape_markup`）：由 `deeparche/__init__.py` 显式导出、`CONTRACT.md`
    列为稳定契约，但 **TUI 尚未落地** ⇒ 仓库内无生产调用者。
    **不要删**（删即破坏公开面）。

    Args:
        text: 不可信内容
        max_chars: 上限字符数
        suffix: 截断后缀

    Returns:
        截断后的文本
    """
    if text is None:
        return ""
    if len(text) <= max_chars:
        return text
    return text[:max_chars] + suffix
