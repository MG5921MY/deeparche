"""
CLI 反馈与流式消费（B3 2026-09-12——自 cli/main.py 拆出；T5 迁移到 Harness）。

职责：语义级反馈 emit（颜色映射）、命令后成本打印、环境块剥离、
`HarnessService.turn.stream` 事件消费（spinner/渲染——回合内展示负责方）。

事件名与本仓既有 DisplayEvent 契约一致（`text` / `reasoning` / ...），
本模块只做**展示分派**，不建第二套 stream/parser。
"""

from __future__ import annotations

import re
import sys
from typing import Any

from deeparche.core.types import CANCELLED_MARKER
from deeparche.llm.pricing import UNSET
from deeparche.product.cli.banner import render_turn_footer, render_user_ts
from deeparche.product.cli.colors import DIM, GREEN, RED, RESET, YELLOW
from deeparche.product.cli.history import OutputHistory
from deeparche.product.cli.renderer import DisplayRenderer, StatusIndicator

_TYPE_REASONING = "reasoning"
_TYPE_REASONING_END = "reasoning_end"
_TYPE_TEXT = "text"
_TYPE_TOOL_CALL = "tool_call"
_TYPE_TOOL_RESULT = "tool_result"
_TYPE_CONFIRM_REQUEST = "confirm_request"
_TYPE_COMPACTION = "compaction"
_TYPE_DONE = "done"
_TYPE_ERROR = "error"
_TYPE_WARN = "warn"

#: 命令后打印成本状态的命令（对话结束/分叉语义——与 handler 标记同源）。
_POST_COST_COMMANDS = frozenset({"/new"})

# CLI 渲染反馈（api 命令 emit 语义级反馈 → CLI ANSI 着色）
_LEVEL_COLORS = {"ok": GREEN, "warn": YELLOW, "err": RED, "dim": DIM, "info": ""}


def _cli_emit(text: str, level: str = "info") -> None:
    """语义级反馈打印（CLI ANSI 着色——命令/服务 emit 回调）。"""
    color = _LEVEL_COLORS.get(level, "")
    sys.stdout.write(f"{color}{text}{RESET if color else ''}\n")
    sys.stdout.flush()


def print_cost_text(text: str, *, prefix: str = "  ") -> None:
    """打印 Harness 成本摘要（失败可见——不静默）。"""
    try:
        for line in str(text).splitlines() or [""]:
            print(f"{DIM}{prefix}{line}{RESET}")
    except Exception as exc:                                   # noqa: BLE001
        print(f"{YELLOW}  ⚠ 成本摘要显示失败: {exc}{RESET}")


def print_cost_line(tracker: Any, *, context_window: Any = None,
                    multimodal: bool = False, last_call: Any = UNSET,
                    prefix: str = "  ") -> None:
    """打印成本摘要（成本展示单源——展示层三行版）。"""
    try:
        text = tracker.format_summary(
            context_window=context_window, multimodal=multimodal,
            last_call=last_call)
        print_cost_text(text, prefix=prefix)
    except Exception as exc:                                   # noqa: BLE001
        print(f"{YELLOW}  ⚠ 成本摘要显示失败: {exc}{RESET}")


def _print_post_command_cost(spec: Any, command_ctx: Any,
                             cost_display: bool) -> None:
    """对话结束命令后打印成本状态（new 累计 0 / fork 继承；无本轮段）。"""
    if not ((getattr(getattr(spec, "handler", None), "_needs_post_cost", False)
             or getattr(command_ctx, "_needs_post_cost", False))
            and cost_display):
        return
    try:
        _win = getattr(getattr(command_ctx.components, "compaction", None),
                       "max_tokens", None)
        _multimodal = bool(
            (command_ctx.loop.capabilities or {}).get("modalities"))
        print_cost_line(command_ctx.cost_tracker, context_window=_win,
                        multimodal=_multimodal, last_call=None)
    except Exception as exc:                                   # noqa: BLE001
        print(f"{YELLOW}  ⚠ 成本摘要显示失败: {exc}{RESET}")


def print_command_cost(control: Any, name: str, cost_display: bool, *,
                       context_window: int | None = None,
                       ok: bool = True) -> None:
    """命令后成本状态（/new；/sessions fork 成功时——与 handler 标记同源）。"""
    if not cost_display:
        return
    parts = str(name or "").split()
    head = parts[0].lower() if parts else ""
    post = head in _POST_COST_COMMANDS or (
        head == "/sessions" and len(parts) > 1
        and parts[1].lower() == "fork" and ok)
    if not post:
        return
    try:
        print_cost_text(control.cost_summary(context_window=context_window))
    except Exception as exc:                                   # noqa: BLE001
        print(f"{YELLOW}  ⚠ 成本摘要显示失败: {exc}{RESET}")


def print_user_timestamp(stream: Any) -> None:
    """展示本次用户输入的入队时间（与 resume 的 user ui_ts 同一源）。"""
    accepted = getattr(stream, "accepted", None)
    ts = str(getattr(accepted, "ts", "") or "")
    render_user_ts(ts)


def _stream_display_meta(stream: Any) -> dict:
    """回合完成后的内部 display_meta（未完成/非 TurnStream ⇒ 空，不猜）。"""
    result = getattr(stream, "result", None)
    meta = getattr(result, "display_meta", None)
    return dict(meta) if isinstance(meta, dict) else {}


def _strip_env_details(text: str) -> str:
    """去除用户输入中的 <environment_details> 标签（IDE 注入）。"""
    text = re.sub(r'<environment_details>.*?</environment_details>', '',
                  text, flags=re.DOTALL)
    return text.strip()


def _recycle_notice(extra: dict, display_mode: str) -> str | None:
    """崩溃回收提示策略（2026-09-15 用户定稿——策略 A）。"""
    if not extra.get("recycle"):
        return None
    attempt = int(extra.get("attempt") or 0)
    if display_mode == "compact":
        return None
    if display_mode == "verbose":
        kb = max(1, int(extra.get("bytes") or 0) // 1024)
        return (f"  ⟲ 已回收未送达内容并重试（第 {attempt}/"
                f"{extra.get('max')} 次，剥离约 {kb}KB）")
    return "  ⟲ 已回收未送达内容并重试" if attempt <= 1 else None


def consume_turn(stream: Any, user_input: str, *, verbose: bool,
                 history: OutputHistory, display_mode: str = "normal",
                 work_dir: str = "") -> dict:
    """消费 `HarnessService.turn.stream` 的 DisplayEvent 流（展示职责）。

    - token/思考/工具/压缩/审批事件逐条渲染（与既有 CLI 观感一致）；
    - 审批决策已由 `turn.stream(on_approval=...)` 回调完成，本函数不重复决策；
    - 迭代器提前关闭（Ctrl+C/异常）显式 close，触发回合收口；
    - 返回 runtime 内部 display_meta（user_ts/completed_at/duration_ms/
      generation_ms）+ cancelled/error/text/work_dir（展示行只消费该元数据）。
    """
    renderer = DisplayRenderer(verbose=verbose, history=history,
                               display_mode=display_mode)
    spinner = StatusIndicator()
    first_event = True
    final_text: list[str] = []
    completed = False
    cancelled = False
    error_text = ""
    iterator = iter(stream)
    spinner.start("等待模型响应…")
    try:
        for ev in iterator:
            if first_event:
                spinner.stop()
                first_event = False
            etype = str(getattr(ev, "type", "") or "")
            if etype == _TYPE_REASONING:
                spinner.stop()
                renderer.reasoning_delta(getattr(ev, "delta", "") or "")
            elif etype == _TYPE_REASONING_END:
                if renderer.reasoning_active:
                    renderer.flush_reasoning()
            elif etype == _TYPE_TEXT:
                spinner.stop()
                delta = getattr(ev, "delta", "") or ""
                final_text.append(delta)
                renderer.text_delta(delta,
                                    first_chunk=bool(getattr(
                                        ev, "first_chunk", False)))
            elif etype == _TYPE_TOOL_CALL:
                renderer.tool_call(getattr(ev, "tool_name", "") or "",
                                   getattr(ev, "tool_arguments", None))
                spinner.start(
                    f"执行工具 {getattr(ev, 'tool_name', '') or ''}…")
            elif etype == _TYPE_TOOL_RESULT:
                renderer.tool_result(
                    getattr(ev, "tool_name", "") or "",
                    getattr(ev, "tool_result", None),
                    getattr(ev, "tool_status", None),
                    duration_ms=getattr(ev, "duration_ms", None),
                    error_code=getattr(ev, "error_code", ""))
                spinner.start("等待模型响应…")
            elif etype == _TYPE_CONFIRM_REQUEST:
                spinner.stop()
                if renderer.reasoning_active:
                    renderer.flush_reasoning()
            elif etype == _TYPE_COMPACTION:
                _info = getattr(ev, "extra", None) or {}
                _phase = str(_info.get("phase") or "")
                if _phase == "start":
                    # 只有 actual attempt（sys_internal start 的即时投影）
                    # 才显示“压缩开始”；check 脉冲（无 phase）不冒充。
                    spinner.stop()
                    _text = str(_info.get("text") or "")
                    if _text:
                        print(f"{DIM}  {_text}{RESET}")
                    spinner.start("压缩上下文…")
                elif _phase == "end":
                    spinner.stop()
                    _text = str(_info.get("text") or "")
                    if _text:
                        print(f"{DIM}  {_text}{RESET}")
                # 无 phase = loop 的压缩检查脉冲（检查/未触发/结构性跳过）：
                # 不是 actual start，不播报“压缩开始/已压缩”——actual
                # start/end 已由 sys_internal 即时投影覆盖（去重）。
            elif etype == _TYPE_ERROR:
                spinner.stop()
                error_text = str(getattr(ev, "delta", "") or "unknown error")
                renderer.error(error_text)
            elif etype == _TYPE_WARN:
                notice = _recycle_notice(getattr(ev, "extra", None) or {},
                                         display_mode)
                if notice is not None:
                    print(f"{DIM}{notice}{RESET}")
                elif not (getattr(ev, "extra", None) or {}).get("recycle"):
                    renderer.warn(str(getattr(ev, "delta", "") or ""))
            elif etype == _TYPE_DONE:
                spinner.stop()
                if renderer.reasoning_active:
                    renderer.flush_reasoning()
                _extra = getattr(ev, "extra", None) or {}
                # R4（2026-12-08）：取消/错误终止真值——done 携带
                # `abort_reason`（内核错误终止）或 content=CANCELLED_MARKER
                # （用户取消）。此前只读 finish_reason ⇒ 取消轮误报成功。
                abort_reason = str(_extra.get("abort_reason") or "")
                if abort_reason:
                    # 错误事件已由 _TYPE_ERROR 渲染；这里只补 truth（不重复打印）。
                    error_text = error_text or abort_reason
                elif str(getattr(ev, "content", "") or "") == CANCELLED_MARKER:
                    cancelled = True
                finish_reason = _extra.get("finish_reason")
                if finish_reason in ("length", "max_tokens"):
                    print(f"{YELLOW}  ⚠ 输出已达上限被截断（可调大 "
                          f"max-output-tokens 或 /config 修改）{RESET}")
                elif finish_reason == "content_filter":
                    print(f"{YELLOW}  ⚠ 输出被内容过滤截断{RESET}")
        if bool(getattr(stream, "early_cancelled", False)) or \
                bool(getattr(stream, "cancelled", False)):
            cancelled = True
            completed = False
            spinner.stop()
            if renderer.reasoning_active:
                renderer.flush_reasoning()
        else:
            completed = True
    except KeyboardInterrupt:
        cancelled = True
        spinner.stop()
        renderer.error(CANCELLED_MARKER)
    except Exception as exc:                                   # noqa: BLE001
        error_text = f"{type(exc).__name__}: {exc}"
        spinner.stop()
        renderer.error(error_text)
    finally:
        if not completed and hasattr(iterator, "close"):
            try:
                iterator.close()
            except Exception:                                  # noqa: BLE001
                pass
    if first_event:
        spinner.stop()
    text = "".join(final_text)
    if text:
        history.add("agent_reply", text)
    display_meta = _stream_display_meta(stream)
    if completed and not cancelled and not error_text:
        # 2026-12-12 PLAN-000430：正文流已自带换行时不再补空行
        # （live/history 底部分隔线前一致）；未换行时只补一个换行，
        # 避免 separator 与正文粘连。
        if text and not text.endswith("\n"):
            print()
        render_turn_footer(renderer, display_meta.get("completed_at"),
                           display_meta.get("duration_ms"))
    return {
        "user_ts": str(display_meta.get("user_ts") or ""),
        "completed_at": display_meta.get("completed_at"),
        "duration_ms": display_meta.get("duration_ms"),
        "generation_ms": display_meta.get("generation_ms"),
        "cancelled": cancelled,
        "error": error_text,
        "text": text,
        "work_dir": str(work_dir or ""),
    }
