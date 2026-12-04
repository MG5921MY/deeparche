"""goal 的「续跑来源」实现（**能力自持**——判断与渲染都在本包内）。

为什么放在这里（用户 2026-10-11 架构约束）：

> goal tools 的能力应当**收束到 goal tools 内部**，不能直接和别的相互依赖，避免为某个功能
> 单开实现；正确的实现是**为其作为某类功能实现统一入口**，然后这个 tools 通过这个入口实现
> 需要的功能。

⇒ 续跑的**通用入口**在 `product/orch/continuation.py`（契约 + 注册点 + 注入实现）；
goal 只是它的**一个来源**：要不要续跑、注入什么、间隔多久，全部由本模块判断与渲染。

**注册点**在 `entry.py::register`（与 `/goal` 命令同族）⇒ 总闸 `[tools] product_packs=false`
关掉本包时，工具 / 命令 / **续跑来源**一起消失（不留"来源在、能力不在"的悬空面）。
"""

from __future__ import annotations

from deeparche.product.orch import continuation as C
from deeparche.product.orch import goal as G
from deeparche.product.orch.goal_lifecycle import GoalLifecycle
from deeparche.product.tools.registry import goal_pack_enabled

#: 来源标识（注册名与 `Continuation.source` 同值——展示/审计一致）
NAME = "goal"


class GoalContinuationProvider:
    """`active` 且未越界 ⇒ 请求续跑（投影由 goal_projection 唯一写入）。

    记账已迁到**回合结束**（`goal_projection.complete_turn`），本来源只决定
    "是否起下一回合"、间隔多久、以及间隔期 Ctrl+C 的来源自持暂停动作。
    `auto_continue` 因此只控制驱动器，不再控制记账/投影/gate/pause。
    """

    def __init__(self, tools_config: dict | None = None) -> None:
        self._tools_config = tools_config

    def next_continuation(self, *, work_dir: str, context, session_id: str = "",
                          cost_total: float | None = None,
                          inject_messages: dict | None = None) -> C.Continuation | None:
        # 会话级状态：续跑面由**调用方**给出会话 id（它知道本次续跑属于哪个会话）
        # ——落点与工具面/命令面同一单源（`session_state_of`）。
        if not goal_pack_enabled(tools_config=self._tools_config):
            return None
        lifecycle = GoalLifecycle.for_session(
            work_dir=work_dir, session_id=session_id,
            tools_config=self._tools_config, context=context,
            inject_messages=inject_messages, cost_total=cost_total)
        store, cfg = lifecycle.store, lifecycle.store.goal_cfg
        # 2026-10-19（用户裁定）：`[tools.goal].auto_continue` 默认已改 false ⇒
        # 这里的兜底同步改 false（缺键时不得再默认开启自动续跑）
        if not cfg.get("auto_continue", False):
            return None
        goal = store.load()
        if goal is None or goal.state != G.ACTIVE:
            return None
        reason = G.gate_reason(goal)
        if reason is not None:
            # 回合结束未及记账的兜底：越界必须在控制点前变为 paused。
            lifecycle.pause(reason=reason, by="harness",
                            note=f"续跑控制点闸门暂停（{reason}）")
            return None

        def _pause_from_control_point() -> None:
            """Ctrl+C 间隔期暂停：来源自持状态 + 投影，通用入口不认识 goal。"""
            current = store.load()
            if current is not None and current.state == G.ACTIVE:
                lifecycle.pause(reason=G.PAUSE_MANUAL, by="user",
                                note="续跑间隔期 Ctrl+C")

        # 块已由回合结束的 goal_projection.reconcile 写入；本来源 inject=False
        # 避免第二 writer。`user_input` 仍驱动下一回合。
        return C.Continuation(
            source=NAME,
            text="",
            reason=f"目标续跑（{goal.id}）",
            interval_s=float(cfg.get("continue_interval_s", 4)),
            user_input="（目标续跑）继续推进该目标",
            replace_marker=G.INJECT_MARK_START,
            inject=False,
            on_interrupt=_pause_from_control_point,
        )

    def on_user_activity(self, *, work_dir: str, context, session_id: str = "",
                         cost_total: float | None = None,
                         reason: str = "") -> str:
        """B7：auto_continue 模式下用户新输入/命令/待办 ⇒ goal paused。

        只在 `auto_continue=true` 时接管；手动模式本就等待用户，不因输入暂停。
        不自动 resume（用户必须显式 `/goal resume`）。
        """
        if not goal_pack_enabled(tools_config=self._tools_config):
            return ""
        cfg = G.resolve_goal_config(self._tools_config)
        if not cfg.get("auto_continue", False):
            return ""
        lifecycle = GoalLifecycle.for_session(
            work_dir=work_dir, session_id=session_id,
            tools_config=self._tools_config, context=context,
            cost_total=cost_total)
        goal = lifecycle.store.load()
        if goal is None or goal.state != G.ACTIVE:
            return ""
        lifecycle.pause(
            reason=G.PAUSE_MANUAL, by="user",
            note=reason or "检测到用户新输入/命令——暂停自动续跑")
        return (f"目标 {goal.id} 已暂停（{reason or '用户新输入/命令'}）；"
                "不会自动恢复，继续请 `/goal resume`")
