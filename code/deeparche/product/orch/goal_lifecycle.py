"""goal 生命周期单一入口（F1，2026-11-23）。

边界
----
`goal.py` 是状态机内核：预算、闸门、落盘；本模块是**命令/工具/回合/恢复**
共用的编排入口，统一执行：

    validate -> transition -> cost baseline -> projection -> wake

`wake` 由状态机的 `_wake` 持有；本模块不新增第二状态、第二投影或第二成本源。
命令面、工具面、`after_turn`、API restart guard 都只调用本模块，不再各自
调用 `set_goal/resume/record_round` 后另拼投影。

G-03 的 `TurnOutcome` 只从既有 EventLog 的 turn/tool 事件派生；不读模型
自述、不写 EventLog、不新增 streak 存储。streak 仍只存在 `Goal` 状态里。
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from deeparche.product.orch import goal as G

#: 连续相同 (tool name, arguments) 达到该次数视为 hard loop（cline hard=5）。
HARD_LOOP_REPEAT = 5


def validate_budget(**values: Any) -> None:
    """预算/增量统一校验的公开入口（状态机内部同样调用）。"""
    G.validate_budget(**values)


@dataclass(frozen=True)
class TurnOutcome:
    """一轮的客观 outcome（只由 turn/tool 事件派生）。"""

    tool_calls: int
    tool_ok: int
    tool_failed: int
    hard_loop: bool = False
    reliable: bool = True

    @property
    def progressed(self) -> bool | None:
        """True/False/None——无可靠 outcome 时宁可不计，不猜模型自述。"""
        if not self.reliable:
            return None
        if self.tool_calls <= 0:
            return False
        if self.hard_loop:
            return False
        return self.tool_ok > 0


def _call_signature(name: str, args: Any) -> str:
    try:
        payload = json.dumps(args, ensure_ascii=False, sort_keys=True,
                             default=str, separators=(",", ":"))
    except (TypeError, ValueError):
        payload = str(args)
    return f"{name}\x00{payload}"


def _max_identical_run(signatures: list[str]) -> int:
    if not signatures:
        return 0
    best = run = 1
    for previous, current in zip(signatures, signatures[1:]):
        run = run + 1 if current == previous else 1
        best = max(best, run)
    return best


def derive_turn_outcome(context: Any) -> TurnOutcome | None:
    """从 context.events 的最后一个用户回合派生 TurnOutcome。

    - 无 assistant/tool 事件 ⇒ None（无法可靠判定）；
    - 有 assistant 但无 tool call ⇒ False（普通文本/模型自述不算进展）；
    - tool call 有结果缺失 ⇒ None；
    - 全部结果 error ⇒ False；
    - 成功且无重复 hard loop ⇒ True；
    - 重复相同 (name + arguments) >= HARD_LOOP_REPEAT ⇒ False。
    """
    events = list(getattr(context, "events", ()) or ())
    start = -1
    for i, event in enumerate(events):
        if getattr(event, "kind", "") != "turn":
            continue
        turn_raw = (getattr(event, "payload", {}) or {}).get("turn") or {}
        if isinstance(turn_raw, Mapping) and turn_raw.get("role") == "user":
            start = i
    if start < 0:
        return None

    from deeparche.core.types import Turn

    calls: list[tuple[str, Any]] = []
    results: list[str | None] = []
    assistant_seen = False
    tool_seen = False
    for event in events[start + 1:]:
        if getattr(event, "kind", "") != "turn":
            continue
        raw = (getattr(event, "payload", {}) or {}).get("turn") or {}
        if not isinstance(raw, Mapping):
            continue
        try:
            turn = Turn.from_dict(raw)
        except Exception:                                         # noqa: BLE001
            continue
        if turn.role == "assistant":
            assistant_seen = True
            for part in turn.parts:
                if part.type == "tool_call":
                    calls.append((str(part.tool_name or ""),
                                  part.tool_arguments))
        elif turn.role == "tool":
            tool_seen = True
            for part in turn.parts:
                if part.type == "tool_result":
                    results.append(part.error_code)
    if not assistant_seen and not tool_seen:
        return None
    if not calls:
        return TurnOutcome(tool_calls=0, tool_ok=0, tool_failed=0)

    signatures = [_call_signature(name, args) for name, args in calls]
    hard_loop = _max_identical_run(signatures) >= HARD_LOOP_REPEAT
    if len(results) < len(calls):
        return TurnOutcome(
            tool_calls=len(calls),
            tool_ok=sum(1 for error in results if not error),
            tool_failed=sum(1 for error in results if error),
            hard_loop=hard_loop,
            reliable=False)
    ok = sum(1 for error in results if not error)
    failed = sum(1 for error in results if error)
    return TurnOutcome(tool_calls=len(calls), tool_ok=ok,
                       tool_failed=failed, hard_loop=hard_loop)


def _cost_total_from_tracker(tracker: Any) -> float | None:
    if tracker is None:
        return None
    try:
        return float(getattr(tracker, "total_cost"))
    except (AttributeError, TypeError, ValueError):
        return None


class GoalLifecycle:
    """单一编排入口；调用方只提供 store/context/cost provider。"""

    def __init__(self, store: G.GoalStore, *, context: Any = None,
                 inject_messages: dict | None = None,
                 cost_provider: Any = None) -> None:
        self.store = store
        self.context = context
        self.inject_messages = inject_messages
        self._cost_provider = cost_provider

    @classmethod
    def for_command(cls, ctx: Any, tools_config: dict | None = None) -> "GoalLifecycle":
        from deeparche.product.tools._state import session_state_of
        work_dir = str(getattr(ctx, "work_dir", "") or os.getcwd())
        store = G.GoalStore(
            work_dir, tools_config=tools_config,
            state=session_state_of(
                work_dir, getattr(ctx, "current_session_id", "") or "",
                tool="goal"))
        return cls(
            store, context=getattr(ctx, "context", None),
            inject_messages=getattr(getattr(ctx, "components", None),
                                    "inject_messages", None),
            cost_provider=lambda: _cost_total_from_tracker(
                getattr(ctx, "cost_tracker", None)))

    @classmethod
    def for_tool(cls, registry: Any, work_dir: str,
                 tools_config: dict | None = None) -> "GoalLifecycle":
        from deeparche.product.tools._state import get_tool_state
        store = G.GoalStore(
            work_dir, tools_config=tools_config,
            state=get_tool_state(registry, "goal"))
        context_getter = getattr(registry, "context_getter", None)
        cost_getter = getattr(registry, "cost_getter", None)

        def _context():
            try:
                return context_getter() if callable(context_getter) else None
            except Exception:                                     # noqa: BLE001
                return None

        def _cost():
            try:
                return float(cost_getter()) if callable(cost_getter) else None
            except (TypeError, ValueError):
                return None

        return cls(
            store, context=_context(),
            inject_messages=getattr(registry, "inject_messages", None),
            cost_provider=_cost)

    @classmethod
    def for_session(cls, *, work_dir: str, session_id: str,
                    tools_config: dict | None, context: Any = None,
                    inject_messages: dict | None = None,
                    cost_total: float | None = None) -> "GoalLifecycle":
        from deeparche.product.tools._state import session_state_of
        store = G.GoalStore(
            work_dir, tools_config=tools_config,
            state=session_state_of(work_dir, session_id, tool="goal"))
        return cls(store, context=context, inject_messages=inject_messages,
                   cost_provider=lambda: cost_total)

    # ---- transition + projection -------------------------------------
    def _cost(self, override: float | None = None) -> float | None:
        if override is not None:
            validate_budget(cost_total=override)
            return float(override)
        try:
            value = self._cost_provider() if callable(self._cost_provider) else None
        except (TypeError, ValueError):
            value = None
        if value is not None:
            validate_budget(cost_total=value)
            return float(value)
        return None

    def project(self, goal: G.Goal | None) -> None:
        if self.context is None:
            return
        from deeparche.product.orch.goal_projection import reconcile
        reconcile(self.context, goal, cfg=self.store.goal_cfg,
                  inject_messages=self.inject_messages)

    def set(self, text: str, *, by: str = "user", max_rounds: int | None = None,
            max_cost: float | None = None,
            max_no_progress: int | None = None) -> G.Goal:
        validate_budget(max_rounds=max_rounds, max_cost=max_cost,
                        max_no_progress=max_no_progress)
        goal = G.set_goal(
            self.store, text, by=by, max_rounds=max_rounds,
            max_cost=max_cost, max_no_progress=max_no_progress,
            cost_total=self._cost())
        self.project(goal)
        return goal

    def pause(self, *, reason: str = G.PAUSE_MANUAL, note: str = "",
              by: str = "") -> G.Goal:
        goal = G.pause(self.store, reason=reason, note=note, by=by)
        self.project(goal)
        return goal

    def resume(self, *, by: str = "user", add_rounds: int = 0,
               add_cost: float = 0.0, note: str = "") -> G.Goal:
        validate_budget(add_rounds=add_rounds, add_cost=add_cost)
        goal = G.resume(self.store, by=by, add_rounds=add_rounds,
                        add_cost=add_cost, note=note,
                        cost_total=self._cost())
        self.project(goal)
        return goal

    def finish(self, *, by: str = "user", note: str = "") -> G.Goal:
        goal = G.finish(self.store, by=by, note=note)
        self.project(goal)
        return goal

    def update_text(self, text: str, *, by: str = "user",
                    note: str = "") -> G.Goal:
        goal = G.update_text(self.store, text, by=by, note=note)
        self.project(goal)
        return goal

    def lock(self, *, by: str = "user", note: str = "") -> G.Goal:
        goal = G.lock(self.store, by=by, note=note)
        self.project(goal)
        return goal

    def unlock(self, *, by: str = "user", note: str = "") -> G.Goal:
        goal = G.unlock(self.store, by=by, note=note)
        self.project(goal)
        return goal

    def request_finish(self, *, by: str = "user", note: str = "") -> G.Goal:
        goal = G.request_finish(self.store, by=by, note=note)
        self.project(goal)
        return goal

    def complete_turn(self, *, count: bool = True,
                      cost_total: float | None = None,
                      outcome: TurnOutcome | None = None) -> G.Goal | None:
        goal = self.store.load()
        if goal is not None and goal.state == G.ACTIVE and count:
            if outcome is None and self.context is not None:
                outcome = derive_turn_outcome(self.context)
            goal = G.record_round(
                self.store, rounds=1, cost_total=self._cost(cost_total),
                progressed=(outcome.progressed if outcome is not None else None))
        self.project(goal)
        return goal

    def restart_guard(self, *, cost_total: float | None = None) -> str:
        goal, hint = G.mark_runtime(self.store, cost_total=self._cost(cost_total))
        if goal is not None:
            self.project(goal)
        return hint


def restart_guard(*, work_dir: str, session_id: str,
                  tools_config: dict | None, cost_total: float | None = None,
                  enabled: bool = True) -> str:
    """CLI/API 共用的会话恢复重启保护（无 sid ⇒ 安全跳过）。"""
    if not enabled or not str(session_id or "").strip():
        return ""
    lifecycle = GoalLifecycle.for_session(
        work_dir=work_dir, session_id=str(session_id),
        tools_config=tools_config, context=None, cost_total=cost_total)
    return lifecycle.restart_guard(cost_total=cost_total)


__all__ = [
    "GoalLifecycle", "TurnOutcome", "HARD_LOOP_REPEAT",
    "derive_turn_outcome", "restart_guard", "validate_budget",
]
