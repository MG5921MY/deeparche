"""goal 状态投影（**唯一 writer**：goal.json → user 前缀块）。

为什么单独成模块
----------------
`goal.json` 是唯一状态真源；注入块只是状态的**纯投影**。此前块由手动/自动
续跑各自注入，`pause` / `complete` / `update` / resume / restart 不会同步
⇒ 旧 active 块可能在 paused/done 下继续存活（用户实测根因）。

本模块只做两件事：

1. `reconcile`：按当前 `Goal` 生成整段 block，按 marker **原地更新**
   （没有则注入；无 goal 则移除）；只走 `user` 级别，system 字节零变化；
2. `complete_turn`：回合边界的一次性生命周期动作——active 记一轮、应用闸门、
   然后 reconcile；paused/done 只 reconcile，不再记账。

投影 marker 是协议（`goal.INJECT_MARK_START/END`）；每轮按 marker 替换，
不堆叠、不产生第二状态文件。结构化通知外壳复用 `system_notice.wrap`，
与自动续跑原路径一致（模型可区分系统下发的目标与用户真实发言）。
"""

from __future__ import annotations

import warnings
from typing import Any

from deeparche.product.orch import goal as G
from deeparche.product.orch.system_notice import wrap


def _goal_entries(context: Any) -> list[dict]:
    try:
        entries = context.list_persistent()
    except (AttributeError, TypeError):
        return []
    return [p for p in entries
            if isinstance(p, dict) and G.INJECT_MARK_START in str(p.get("text", ""))]


def reconcile(context: Any, goal: G.Goal | None, *,
              cfg: dict | None = None,
              inject_messages: dict | None = None,
              text_max: int | None = None) -> str | None:
    """把 goal 状态投影到 context 的 persistent 面（**幂等**）。

    - `goal is None`：移除所有带 goal marker 的 persistent 段；
    - active：生成 active block；paused：生成 paused 终止块；
      done：**无 block**（与 none 一样移除）；
    - 已有 marker ⇒ 原地更新（保 id/顺序），否则追加 user 段；
    - 重复 marker 段会被收拢为一段（不留下第二份 active/paused 块）；
    - 只写 `user` 级别；system 永不触碰。
    """
    block = G.render_block(goal, cfg=cfg, inject_messages=inject_messages,
                           text_max=text_max)
    # `[tools.goal].inject=false` 是「不投影」而非「保留旧块」：统一按
    # 无 block 处理，确保配置关闭后旧的 active/paused 段也被移除。
    if block is not None and cfg is not None and not bool(
            cfg.get("inject", True)):
        block = None
    if context is None:
        return block

    existing = _goal_entries(context)
    if block is None:
        for entry in existing:
            context.remove_persistent_id(str(entry.get("id", "")))
        return None

    wrapped = wrap("continuation", block)
    owner = f"goal:{goal.id}"
    if not existing:
        context.inject_persistent(wrapped, level="user", managed_by=owner)
        return block

    first = existing[0]
    first_id = str(first.get("id", ""))
    # 任何旧段（包括 system 级别/重复 marker）都不得保留为第二 writer。
    for entry in existing[1:]:
        context.remove_persistent_id(str(entry.get("id", "")))
    if str(first.get("level", "user")) != "user" or not first_id:
        context.remove_persistent_id(first_id)
        context.inject_persistent(wrapped, level="user", managed_by=owner)
    elif str(first.get("managed_by") or "") != owner:
        # 旧 checkpoint 的 goal 块没有 owner：补标（remove + 重注），
        # 不保留 unmanaged 的第二 writer。
        context.remove_persistent_id(first_id)
        context.inject_persistent(wrapped, level="user", managed_by=owner)
    elif not context.update_persistent(first_id, wrapped):
        context.remove_persistent_id(first_id)
        context.inject_persistent(wrapped, level="user", managed_by=owner)
    return block


def _clear_goal_projection(context: Any, *, stacklevel: int = 3) -> bool:
    """pack off：移除当前派生 goal block；不改 EventLog/goal.json。

    context 不可用时不能静默当作已清理——调用方必须看到 warning。
    """
    if context is None:
        warnings.warn(
            "[goal] pack 已关闭，但 context 不可用——无法移除当前 goal 投影块",
            RuntimeWarning, stacklevel=stacklevel)
        return False
    reconcile(context, None)
    return True


def _store_for_session(work_dir: str, session_id: str,
                       tools_config: dict | None) -> G.GoalStore:
    from deeparche.product.tools._state import session_state_of
    return G.GoalStore(
        work_dir, tools_config=tools_config,
        state=session_state_of(work_dir, session_id, tool="goal"))


def complete_turn(context: Any, store: G.GoalStore, *, count: bool = True,
                  cost_total: float | None = None,
                  inject_messages: dict | None = None,
                  outcome: Any = None) -> G.Goal | None:
    """回合结束时应用 goal 生命周期并投影（单一 writer）。

    `count=True` 且目标为 active ⇒ 生命周期入口记一轮；默认从既有
    turn/tool 事件派生 TurnOutcome，越界由状态机无条件暂停。
    paused 不记账且保留终止块；done/none 不记账并移除旧块。
    """
    from deeparche.product.orch.goal_lifecycle import GoalLifecycle
    lifecycle = GoalLifecycle(store, context=context,
                              inject_messages=inject_messages)
    return lifecycle.complete_turn(count=count, cost_total=cost_total,
                                   outcome=outcome)


def complete_session_turn(*, work_dir: str, session_id: str, context: Any,
                          tools_config: dict | None = None,
                          count: bool = True,
                          cost_total: float | None = None,
                          inject_messages: dict | None = None,
                          enabled: bool = True) -> G.Goal | None:
    """按当前会话执行回合生命周期；pack off 只清当前派生块，不触状态。"""
    from deeparche.product.orch.goal_lifecycle import GoalLifecycle
    from deeparche.product.tools.registry import goal_pack_enabled
    if not enabled or not goal_pack_enabled(tools_config=tools_config):
        _clear_goal_projection(context)
        return None
    lifecycle = GoalLifecycle.for_session(
        work_dir=work_dir, session_id=session_id, tools_config=tools_config,
        context=context, inject_messages=inject_messages, cost_total=cost_total)
    return lifecycle.complete_turn(count=count, cost_total=cost_total)


def reconcile_session(*, work_dir: str, session_id: str, context: Any,
                      tools_config: dict | None = None,
                      inject_messages: dict | None = None,
                      enabled: bool = True) -> G.Goal | None:
    """恢复会话后按 goal.json 重投影；pack off 时只移除 stale block。"""
    if not enabled:
        _clear_goal_projection(context)
        return None
    store = _store_for_session(work_dir, session_id, tools_config)
    goal = store.load()
    reconcile(context, goal, cfg=store.goal_cfg,
              inject_messages=inject_messages)
    return goal


__all__ = [
    "reconcile", "complete_turn", "complete_session_turn", "reconcile_session",
]
