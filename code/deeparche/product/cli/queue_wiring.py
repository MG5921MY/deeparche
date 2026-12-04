"""CLI 输入队列接线（批5 2026-09-22——四类 handler 全部指向既有 CLI 路径）。

职责：把 `InputQueue` 装进 `_CliEnv`（`env.input_queue`）并提供两个 router：
- `env.confirm_router(ev, loop)`：consume 的审批事件 → 队列
  control 消息（handler 执行 `resolve_confirm_interactive`——展示/审计单源）；
- `env.cancel_router(loop, subagent_mgr)`：SIGINT/console Ctrl → 队列 control
  消息（handler 执行 loop.cancel + 子代理级联取消——单源）。

队列零业务：本模块只做接线（handler 即既有函数）；审计事件留在
`env.input_queue_events`（有界 deque——诊断/测试）。
"""

from __future__ import annotations

import time
from collections import deque
from typing import Any

from deeparche.product.channels import BUILTIN_CLI_SOURCE
from deeparche.product.orch.input_queue import (
    KIND_CANCEL,
    KIND_COMMAND,
    KIND_CONFIRM,
    KIND_USER_TEXT,
    InputHandlers,
    InputQueue,
)

EVENTS_KEEP = 128


def install_cli_input_queue(env: Any) -> InputQueue:
    """构造并安装 CLI 输入队列（幂等——重复调用返回既有队列）。"""
    existing = getattr(env, "input_queue", None)
    if existing is not None:
        return existing

    events: deque = deque(maxlen=EVENTS_KEEP)

    def _on_event(event: str, payload: dict) -> None:
        events.append((time.time(), event, dict(payload)))

    def _user_text(payload: dict) -> str:
        # 业务文本 → 既有回合路径（run_turn 单入口）；
        # 0.26.1：入队时刻 ts 透传（用户消息 ts 单源——队列打点）
        from deeparche.product.cli.repl import _run_user_turn
        return _run_user_turn(env, payload["text"],
                              user_ts=payload.get("ts"))

    def _command(payload: dict) -> str:
        # 业务命令 → 既有分发路径；命令语义=输入一轮（入队后续 user_text）
        from deeparche.product.cli.repl import _dispatch_business_command
        run_text = _dispatch_business_command(env, payload["text"])
        if run_text:
            env.input_queue.enqueue(KIND_USER_TEXT, {"text": run_text},
                                    source=BUILTIN_CLI_SOURCE)
        return "continue"

    def _confirm(payload: dict) -> str:
        # 审批回复 → 既有单源交互（面板/弹窗/resolve/审计）
        from deeparche.product.cli.approval_ui import resolve_confirm_interactive
        return resolve_confirm_interactive(
            payload["event"], payload["loop"],
            source=payload.get("source", "主代理"),
            # T3-P2 追补：**审批落点与会话同源**——此前不传 ⇒ 回退 cwd，
            # 与 `/pending` 的 `ctx.work_dir` 可能不一致（同一会话看不到自己的待批）。
            work_dir=(env.work_dir or None))

    def _cancel(payload: dict) -> bool:
        # 取消 → 既有取消回路（主 loop + 子代理级联——单源）
        loop = payload.get("loop")
        if loop is not None:
            try:
                loop.cancel()
            except Exception:
                pass
        mgr = payload.get("subagent_mgr")
        if mgr is not None:
            try:
                mgr.cancel_all_subagents()
            except Exception:
                pass
        return True

    queue = InputQueue(InputHandlers(
        user_text=_user_text,
        command=_command,
        confirm=_confirm,
        cancel=_cancel,
    ), on_event=_on_event)
    env.input_queue = queue
    env.input_queue_events = events

    def _confirm_router(ev: Any, loop: Any) -> str:
        """consume 审批路由（返回决策——展示单源在 handler 内）。"""
        r = queue.enqueue(KIND_CONFIRM,
                          {"event": ev, "loop": loop},
                          source=BUILTIN_CLI_SOURCE)
        return r.result if r.accepted else "deny"

    def _cancel_router(loop: Any, subagent_mgr: Any = None) -> None:
        """SIGINT/console Ctrl 取消路由（既有取消回路经队列——审计可见）。"""
        queue.enqueue(KIND_CANCEL, {"loop": loop, "subagent_mgr": subagent_mgr},
                      source=BUILTIN_CLI_SOURCE)

    env.confirm_router = _confirm_router
    env.cancel_router = _cancel_router
    return queue
