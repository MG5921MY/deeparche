"""code_index —— `/code_index` 用户面命令（手动控制向量索引）。

命令面与工具面共用 `entry.process_entry`：命令只用 ctx 里的 ToolHost 执行
同一个 process entry，不另起子进程、不保留第二套 inline 实现。
"""

from __future__ import annotations

from deeparche.core.command_grammar import CommandResult
from deeparche.product.orch.actions.base import (
    L_ERR,
    L_OK,
    CommandContext,
)

_USAGE = ('用法：/code_index [status] | /code_index index | '
          '/code_index query "<文本>" | /code_index reset')

_ACTIONS = ("status", "index", "query", "reset")


def _process_host(ctx: CommandContext):
    tools = getattr(ctx, "tools", None)
    host = getattr(tools, "process_host", None)
    if host is None:
        host = getattr(ctx, "tool_host", None)
    return host


def cmd_code_index(ctx: CommandContext, arg: str) -> CommandResult:
    """手动控制向量索引（status / index / query / reset）。"""
    from deeparche.product.tools.packs.code_index import entry as E

    tokens = (arg or "").strip().split(None, 1)
    sub = tokens[0].lower() if tokens else "status"
    rest = tokens[1].strip() if len(tokens) > 1 else ""

    if sub not in _ACTIONS:
        ctx.emit(f"未知子命令 {sub!r}\n{_USAGE}", L_ERR)
        return CommandResult.user_error("unknown_subcommand", "")
    if sub == "query" and not rest:
        ctx.emit(f"query 需要文本参数（问题/关键词）\n{_USAGE}", L_ERR)
        return CommandResult.user_error("missing_value", "")

    host = _process_host(ctx)
    if host is None:
        ctx.emit(
            "错误: /code_index 需要 ToolHost process 环境"
            "（命令层无法复用工具 process entry）", L_ERR)
        return CommandResult.user_error("unavailable", "")
    result = host.run(
        E.PROCESS_ENTRY,
        {"action": sub, "text": rest if sub == "query" else ""},
        timeout_s=600.0 if sub == "index" else 120.0,
    )
    text = result.text or "错误: process 无输出"
    ok = not result.error_code and not text.startswith(("错误", "Error:"))
    ctx.emit(text, L_OK if ok else L_ERR)
    return (CommandResult.ok_result() if ok
            else CommandResult.user_error("operation_failed", text))