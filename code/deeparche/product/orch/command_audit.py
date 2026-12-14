"""命令审计落盘（**单源**——CLI 与服务面共用，2026-10-17）。

问题（真实缺口）
----------------
命令文本与命令输出**此前零落盘**：`messages_log` 无、WAL 无、`audit.log` 只记
审批决策 ⇒ 审计缺"**用户做了什么 + 系统回了什么**"（`/revert` / `/compact`
这类会改会话的命令尤其不可回溯）。

本模块提供**唯一**的命令执行入口（落盘 + 调用 handler）——两面共用，避免
"CLI 写一份、服务面写一份"的两条实现。

存储形态（Phase B 2026-10-23）
------------------------------
两条 `sys_command` 事件：`direction="input"`（命令本身）+
`direction="output"`（其输出），由 `call_id` 配对——事件流是唯一写入源；
`messages_log` 由 transcript 派生（本模块不再 append）。

模型可见性 / 持久性
-------------------
- `sys_command` 非协议 kind ⇒ 不进模型上下文（纯审计/UI）；
- `critical=True` ⇒ 编辑器 fsync 后 ack；resume 从事件重建。
"""

from __future__ import annotations

import warnings
from typing import Any
from uuid import uuid4

from deeparche.core.command_grammar import CommandResult, parse
from deeparche.product.orch.roles import command_message


def run_command(ctx: Any, spec: Any, arg: str) -> CommandResult:
    """执行命令并落盘审计（**唯一入口**——CLI / 服务面共用）。

    落盘在 handler **之后**：命令可能**替换** `messages_log`（`/new` / `/sessions resume`
    /`/fork`）——之后落盘保证 `input`/`output` **成对**落在同一个（当前生效的）
    日志里，不产生无配对的孤儿记录。

    `/cd` / `/workspace use` 是**重装配换 session**：旧 Context/journal 已收口。
    面的解析器（`_resolve_command_context`）此时返回**新当前 session** 的
    CommandContext，审计写新 journal；旧 ctx 保持原样（旧 title 线程仍持有
    旧 Context/session_id）。解析失败 ⇒ 不写旧 journal、只发可见 warning。

    Args:
        ctx: 命令上下文（`CommandContext`——自带 `messages_log` / `session_mgr`
            / `current_session_id` / `cost_tracker` / `loop`）
        spec: 命令注册表条目（用其 `name` 与 `handler`）
        arg: 命令参数原文
    """
    name = str(getattr(spec, "name", "") or "")
    call_id = f"cmd-{uuid4().hex[:12]}"
    chunks: list[str] = []
    result: CommandResult | None = None

    # 单一规格先校验：unknown_subcommand / unexpected_argument /
    # missing_value / invalid_choice 都不得进入 handler。
    grammar = getattr(spec, "grammar", None)
    if grammar is not None:
        parsed = parse(grammar, f"{name} {arg}".strip())
        ctx.parsed_args = parsed
        if parsed.errors:
            messages = [issue.message for issue in parsed.errors]
            for message in messages:
                _emit(ctx, message, "err")
            result = CommandResult.user_error(
                parsed.errors[0].code, "\n".join(messages))
            ctx.last_command_result = result
            _record_pair(ctx, name, arg, messages, result.message, call_id)
            return result
    else:
        ctx.parsed_args = None

    # 捕获 `ctx.emit`（命令输出的**唯一**通道）——raw chunks 永远留存；
    # 当前输出始终上屏（`[display.commands]` 只作用于历史/重放展示）。
    orig_emit = getattr(ctx, "emit", None)
    if callable(orig_emit):
        def _capture(text: Any, level: str = "info") -> Any:
            chunks.append(str(text))
            return orig_emit(text, level)

        ctx.emit = _capture
    err = ""
    try:
        returned = spec.handler(ctx, arg)
        if isinstance(returned, CommandResult):
            result = returned
        else:
            result = CommandResult.internal_error(
                "invalid_handler_result",
                f"handler 必须返回 CommandResult；实际："
                f"{type(returned).__name__}")
    except KeyboardInterrupt:
        # 交互中断不是命令失败；继续走 CLI 既有的“命令已打断/会话已保存”路径。
        result = CommandResult.internal_error("interrupted", "KeyboardInterrupt")
        raise
    except Exception as exc:                         # noqa: BLE001 —— 审计后转 typed 结果
        err = f"{type(exc).__name__}: {exc}"
        _emit(ctx, f"命令执行失败（{err}）", "err")
        result = CommandResult.internal_error("exception", err)
    finally:
        if callable(orig_emit):
            ctx.emit = orig_emit
        if result is None:
            result = CommandResult.internal_error(
                "missing_result", "handler 未产生 CommandResult")
        ctx.last_command_result = result
        audit_ctx = _resolve_audit_context(ctx, result)
        if audit_ctx is not None:
            _record_pair(audit_ctx, name, arg, chunks, err, call_id)
    return result


def _resolve_audit_context(ctx: Any, result: CommandResult) -> Any:
    """命令重装配换 session 后，改用**新当前 session** 的 CommandContext 落审计。

    `/cd` / `/workspace use` 成功后旧 Context/journal 已收口；command_audit 是
    critical/durable 审计，不能退回旧 journal。但也不得原地改写旧 ctx（旧
    title 异步线程仍持有旧 Context/session_id）——由面的解析器新建上下文。

    返回:
        新/原上下文：本次审计的写入点；
        None：无法安全重建（解析器失败）——调用方**不写旧 journal**，只发
        可见 warning；绝不把审计丢失伪装成成功。
    """
    resolver = getattr(ctx, "_resolve_command_context", None)
    if not callable(resolver):
        return ctx
    try:
        new_ctx = resolver()
    except Exception as exc:                         # noqa: BLE001 —— 不吞审计失败
        warnings.warn(
            "命令审计上下文重绑失败（不写旧 journal）: "
            f"{type(exc).__name__}: {exc}", RuntimeWarning, stacklevel=3)
        return None
    if new_ctx is None:
        return ctx
    new_ctx.command_name = str(getattr(ctx, "command_name", "") or "")
    new_ctx.command_arg = str(getattr(ctx, "command_arg", "") or "")
    new_ctx.parsed_args = getattr(ctx, "parsed_args", None)
    new_ctx.last_command_result = result
    return new_ctx


def _emit(ctx: Any, text: str, level: str = "info") -> None:
    """在审计捕获外发一条可见错误（仍走 ctx.emit 单通道；始终显示）。"""
    fn = getattr(ctx, "emit", None)
    if callable(fn):
        try:
            fn(text, level)
        except TypeError:
            fn(text)


def _record_pair(ctx: Any, name: str, arg: str, chunks: list[str], err: str,
                 call_id: str) -> None:
    """落 `input` + `output` 两条（顺序固定——渲染按序呈现）。"""
    full = f"{name} {arg}".strip()
    _record(ctx, command_message("input", full, command_name=name, arg=arg,
                                 call_id=call_id))
    out = "\n".join(chunks)
    if err:
        out = f"{out}\n[命令异常] {err}".strip()
    _record(ctx, command_message("output", out, command_name=name,
                                 call_id=call_id))


def _record(ctx: Any, msg: dict) -> None:
    """落一条 `sys_command` 事件（事件流唯一；不写 messages_log）。"""
    context = getattr(ctx, "context", None)
    append = getattr(context, "append_control", None)
    if not callable(append):
        warnings.warn(
            "命令审计无法落事件（context 缺少 append_control）——"
            "本次仅屏幕输出", RuntimeWarning, stacklevel=2)
        return
    payload = {
        "direction": str(msg.get("kind") or "input"),
        "command": str(msg.get("command_name") or ""),
        "arg": str(msg.get("arg") or ""),
        "call_id": str(msg.get("call_id") or ""),
        "text": str(msg.get("content") or ""),
        "error": str(msg.get("error") or ""),
    }
    try:
        append("sys_command", payload, critical=True)
    except Exception as exc:                         # noqa: BLE001 —— 不阻断命令
        warnings.warn(f"命令审计事件落盘失败: {exc}", RuntimeWarning,
                      stacklevel=2)


__all__ = ["run_command"]
