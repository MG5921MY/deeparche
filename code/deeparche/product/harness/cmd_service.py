"""CommandService：既有命令能力的薄公共面（不复制 grammar/parser）。

2026-12-07 T4（PLAN-000406 §15.6）：CLI/渠道的命令执行与候选必须与
`ProductRuntime` 同源：

    command.execute(handle, text)      -> ProductRuntime.execute_command
    command.candidates(handle, text)   -> ProductRuntime.command_candidates

2026-12-07 T4.1（PLAN-000406 §15.7 / T4.1 前置）：`execute` 返回
`CommandOutcome`——保留 `request_run` / `last_command_result`，并在命令
改变会话（`/new`、`/sessions resume|fork`、`/cd`、`/workspace use`）时
经 HarnessService 的 rekey 钩子返回可续接的新句柄；不改命令 handler，
不查第二注册表，不另写 parser。
"""

from __future__ import annotations

from contextlib import AbstractContextManager, nullcontext
from typing import Any, Callable

from deeparche.product.harness.contracts import (
    CommandOutcome,
    CommandOutput,
    CommandResultInfo,
    HarnessError,
    SessionHandle,
    SessionReadHandle,
    SessionRef,
)

__all__ = ["CommandService"]


def _result_info(result: Any) -> CommandResultInfo | None:
    """命令结果稳定投影（零 core import；未知形状按失败处理）。"""
    if result is None:
        return None
    status = str(getattr(result, "status", "") or "")
    ok = bool(getattr(result, "ok", status == "ok"))
    raw_exit = getattr(result, "exit_code", None)
    if isinstance(raw_exit, int) and not isinstance(raw_exit, bool):
        exit_code = raw_exit
    elif ok:
        exit_code = 0
    else:
        exit_code = 1 if status == "internal_error" else 2
    return CommandResultInfo(
        ok=ok,
        status=status,
        code=str(getattr(result, "code", "") or ""),
        message=str(getattr(result, "message", "") or ""),
        exit_code=exit_code,
    )


class CommandService:
    """命令执行/候选门面（每个调用都要求已打开会话句柄）。"""

    def __init__(self, runtime_for: Callable[[SessionHandle], Any],
                 error_scope: Callable[[], AbstractContextManager] | None = None,
                 rekey: Callable[[SessionHandle, Any, SessionRef],
                                 SessionHandle] | None = None,
                 write_runtime_for: Callable[[SessionHandle], Any] | None = None,
                 attachment_for: Callable[[Any], Any] | None = None,
                 ) -> None:
        #: 句柄 → 活跃 runtime；由 HarnessService 单源解析（含 generation 校验）。
        self._runtime_for = runtime_for
        #: 写操作/命令执行专用（只读句柄拒绝语义由组合根注入）。
        self._write_runtime_for = write_runtime_for or runtime_for
        #: 只读候选的 attachment 解析（live SessionReadHandle 无 .attachment）。
        self._attachment_for = attachment_for
        #: HarnessService 的稳定错误映射（避免命令面漏出原始异常）。
        self._error_scope = error_scope
        #: 命令改变会话时的 Host rekey/新句柄接续（HarnessService 单源）。
        self._rekey = rekey

    def _scope(self):
        return self._error_scope() if self._error_scope else nullcontext()

    def execute(self, handle: SessionHandle, text: str, *,
                emit: Callable[[str, str], Any] | None = None,
                confirm: Callable[..., bool] | None = None,
                select: Callable[..., Any] | None = None,
                render_history: Callable[..., Any] | None = None,
                ) -> CommandOutcome:
        """执行一条既有命令（命中/失败语义与 ProductRuntime 一致）。

        - 输出经既有 `emit` 通道收集为 `CommandOutput`，同时透传给调用方；
        - `confirm/select/render_history` 原样注入官方 `command_context`
          （与 CLI 命令上下文同源）——不复制交互业务；
        - 命令改变会话时由注入的 rekey 钩子完成 Host registry/lease 迁移
          并返回新句柄；旧句柄由 generation 保护失效。
        """
        with self._scope():
            runtime = self._write_runtime_for(handle)
            lines: list[CommandOutput] = []

            def _emit(text_: str, level: str = "info") -> None:
                line = CommandOutput(level=str(level), text=str(text_))
                lines.append(line)
                if emit is not None:
                    emit(line.text, line.level)

            ctx = runtime.command_context(
                emit=_emit, confirm=confirm, select=select,
                render_history=render_history)
            ok = runtime.execute_command(
                handle.attachment.attachment_id, str(text), ctx=ctx)
            new_ref = getattr(runtime, "session_ref", None)
            changed = (isinstance(new_ref, SessionRef)
                       and new_ref != handle.session_ref)
            new_handle = None
            if changed:
                if self._rekey is None:
                    raise HarnessError(
                        "command_session_changed",
                        "命令改变了会话，但未提供句柄接续",
                        details={"session_id": str(new_ref.session_id)})
                new_handle = self._rekey(handle, runtime, new_ref)
            cancelled = bool(getattr(ctx, "cancelled", False))
            if changed:
                status = "session_changed"
            elif cancelled:
                status = "cancelled"
            elif ok:
                status = "completed"
            else:
                status = "failed"
            return CommandOutcome(
                ok=bool(ok),
                output=tuple(lines),
                request_run=str(getattr(ctx, "request_run", "") or ""),
                last_command_result=_result_info(
                    getattr(ctx, "last_command_result", None)),
                session_ref=new_ref if changed else None,
                new_handle=new_handle,
                cancelled=cancelled,
                status=status,
                cost_display=bool(getattr(ctx, "cost_display", False)),
                verbose=bool(getattr(ctx, "verbose", False)),
            )

    def candidates(self, handle: SessionHandle | SessionReadHandle, text: str,
                   cursor: int | None = None) -> dict:
        """只读命令/参数候选（唯一 resolver 在 ProductRuntime——零复制）。"""
        with self._scope():
            if self._attachment_for is not None:
                attachment = self._attachment_for(handle)
            else:
                attachment = handle.attachment
            runtime = self._runtime_for(handle)
            result = runtime.command_candidates(
                attachment.attachment_id, str(text), cursor=cursor)
            if not isinstance(result, dict):
                raise HarnessError(
                    "internal_error", "command_candidates 返回了非 dict 结果",
                    details={"type": type(result).__name__})
            return dict(result)
