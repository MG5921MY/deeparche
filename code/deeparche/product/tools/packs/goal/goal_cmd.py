"""goal —— `/goal` 用户面命令（会话级目标状态机）。

与工具面（`product/tools/packs/goal/`）的**分工**（这是治理设计，不是实现细节）
--------------------------------------------------------------------------
| 能力 | 工具面（模型可见） | 命令面（用户） |
|---|---|---|
| 定义目标正文 | ✅ `goal_set` | ✅ `/goal set "<text>"` |
| 设/调**预算**（轮次、成本、无进展阈值） | ❌ **不接受** | ✅ `--rounds/--cost/--no-progress` |
| 唤醒 | ⚠ 仅"用户已授权范围内"的暂停态 | ✅ `/goal resume [--rounds +N --cost +M]` |
| 记账（回合 +1 / 成本增量 ⇒ 触发硬闸门） | ❌ | ✅ 回合结束自动记账（无需命令） |
| 修改目标正文（实现过程微调） | ✅ `goal_update`（**锁定态拒绝**） | ✅ `/goal update "<新正文>"` |
| **锁定 / 解锁** | ❌ **无此工具**（模型不能给自己解锁） | ✅ `/goal lock` / `/goal unlock` |
| 锁定后的约束 | 不得修改/变更/关闭；**暂停与推进不受限** | 不受限（用户主权） |

为什么预算只能由用户给：闸门存在的意义是**防成本爆炸**；若模型能自行放宽预算或
自行解闸，闸门就只是装饰。⇒ 工具面不接受预算；越界暂停的唤醒**必须显式加预算**。

记账是**回合生命周期**的一部分：每个 active 用户回合结束都由驱动器调用
`goal.record_round`，不再保留任何手动记账入口。
"""

from __future__ import annotations

from deeparche.core.command_grammar import CommandResult
from deeparche.product.orch import goal as G
from deeparche.product.orch.goal_lifecycle import GoalLifecycle
from deeparche.product.orch.actions.base import (
    L_DIM,
    L_ERR,
    L_INFO,
    L_OK,
    CommandContext,
)

_USAGE = ("用法：/goal [status] | /goal set \"<目标正文>\" [--rounds N --cost M "
          "--no-progress K] | /goal update \"<新正文>\" | "
          "/goal resume [--rounds +N --cost +M] | /goal pause [说明] | "
          "/goal complete [说明] | /goal lock [说明] | /goal unlock")


def _parsed_goal(ctx: CommandContext, arg: str):
    """唯一 grammar 解析入口（handler 不再手扫 rest/flags）。"""
    from deeparche.core.command_grammar import parse
    reg = (getattr(ctx, "tools", None)
           or getattr(ctx, "master_tools", None))
    spec = reg.find_command("/goal") if reg is not None else None
    if spec is None or getattr(spec, "grammar", None) is None:
        raise G.GoalError("命令注册表缺少 /goal grammar——无法解析参数")
    return parse(spec.grammar, f"/goal {arg or ''}".strip())


def _budget_flag(parsed, name: str, *, cast):
    raw = parsed.flags.get(name)
    if raw is None or raw is True or raw == "":
        if raw == "":
            raise G.GoalError(f"{name} 缺少取值")
        return None
    try:
        return cast(raw)
    except ValueError as exc:
        raise G.GoalError(f"{name} 取值非法：{raw!r}") from exc


def cmd_goal(ctx: CommandContext, arg: str, *,
             tools_config: dict | None = None) -> CommandResult:
    """/goal —— 会话级目标状态机（用户面；**预算与唤醒的授权都在这里**）。"""
    # 会话级状态：命令面**本来就知道"当前会话是谁"**（`ctx.current_session_id` 是
    # 命令唯一真源）⇒ 直接给 id；落点与工具面同一单源（`session_state_of`）。
    lifecycle = GoalLifecycle.for_command(ctx, tools_config)
    store = lifecycle.store
    try:
        parsed = _parsed_goal(ctx, arg)
    except G.GoalError as exc:
        ctx.emit(f"{exc}\n{_USAGE}", L_ERR)
        return CommandResult.user_error("invalid_arguments", str(exc))
    if parsed.invalid:
        detail = (parsed.errors[0].message if parsed.errors
                  else "参数非法（未知选项/子命令或缺少取值）")
        ctx.emit(f"{detail}\n{_USAGE}", L_ERR)
        return CommandResult.user_error("invalid_arguments", detail)
    sub = parsed.subcommands[0] if parsed.subcommands else "status"
    body_tokens = list(parsed.positionals)

    if sub == "status":
        status_error = False
        try:
            ctx.emit(G.describe(store.load(), cfg=store.goal_cfg), L_INFO)
        except G.GoalError as exc:
            ctx.emit(f"目标状态不可读：{exc}", L_ERR)
            status_error = True
        ctx.emit(f"落点：{store.path or '内存（未落盘）'}", L_DIM)
        return (CommandResult.user_error("goal_unreadable", "")
                if status_error else CommandResult.ok_result())

    if sub == "set":
        text = body_tokens[0].strip() if body_tokens else ""
        if not text:
            ctx.emit("缺少目标正文：`--rounds/--cost/--no-progress` 只调预算，"
                     f"不替代正文；正文请加引号。\n{_USAGE}", L_ERR)
            return CommandResult.user_error("missing_value", "")
        try:
            g = lifecycle.set(
                text, max_rounds=_budget_flag(parsed, "--rounds", cast=int),
                max_cost=_budget_flag(parsed, "--cost", cast=float),
                max_no_progress=_budget_flag(parsed, "--no-progress", cast=int))
        except G.GoalError as exc:
            ctx.emit(str(exc), L_ERR)
            return CommandResult.user_error("goal_failed", str(exc))
        ctx.emit(f"已建立本会话目标（本次会话即刻生效）：\n"
                 f"{G.describe(g, cfg=store.goal_cfg)}", L_OK)
        return CommandResult.ok_result()

    if sub == "resume":
        try:
            g = lifecycle.resume(
                by="user",
                add_rounds=_budget_flag(parsed, "--rounds", cast=int) or 0,
                add_cost=_budget_flag(parsed, "--cost", cast=float) or 0.0,
                note=" ".join(body_tokens))
        except G.GoalError as exc:
            ctx.emit(str(exc), L_ERR)
            return CommandResult.user_error("goal_failed", str(exc))
        ctx.emit(f"已唤醒（本次会话即刻生效）：\n"
                 f"{G.describe(g, cfg=store.goal_cfg)}", L_OK)
        return CommandResult.ok_result()

    if sub == "pause":
        try:
            g = lifecycle.pause(reason=G.PAUSE_MANUAL,
                                note=" ".join(body_tokens), by="user")
        except G.GoalError as exc:
            ctx.emit(str(exc), L_ERR)
            return CommandResult.user_error("goal_failed", str(exc))
        ctx.emit(f"已暂停（不会自动继续；恢复用 `/goal resume`）：\n"
                 f"{G.describe(g, cfg=store.goal_cfg)}", L_OK)
        return CommandResult.ok_result()

    if sub == "complete":
        try:
            g = lifecycle.finish(by="user", note=" ".join(body_tokens))
        except G.GoalError as exc:
            ctx.emit(str(exc), L_ERR)
            return CommandResult.user_error("goal_failed", str(exc))
        ctx.emit(f"已结束（不得继续推进；新目标用 `/goal set`）：\n"
                 f"{G.describe(g, cfg=store.goal_cfg)}", L_OK)
        return CommandResult.ok_result()

    if sub == "update":
        text = body_tokens[0].strip() if body_tokens else ""
        if not text:
            ctx.emit(f"缺少新正文\n{_USAGE}", L_ERR)
            return CommandResult.user_error("missing_value", "")
        try:
            g = lifecycle.update_text(text, by="user")
        except G.GoalError as exc:
            ctx.emit(str(exc), L_ERR)
            return CommandResult.user_error("goal_failed", str(exc))
        ctx.emit(f"已修改目标正文：\n{G.describe(g, cfg=store.goal_cfg)}", L_OK)
        return CommandResult.ok_result()

    if sub == "lock":
        try:
            g = lifecycle.lock(by="user", note=" ".join(body_tokens))
        except G.GoalError as exc:
            ctx.emit(str(exc), L_ERR)
            return CommandResult.user_error("goal_failed", str(exc))
        ctx.emit("已锁定（模型此后**不得**修改/变更/关闭该目标；"
                 "**暂停与继续推进不受限**；解除用 `/goal unlock`）：\n"
                 f"{G.describe(g, cfg=store.goal_cfg)}", L_OK)
        return CommandResult.ok_result()

    if sub == "unlock":
        try:
            g = lifecycle.unlock(by="user", note=" ".join(body_tokens))
        except G.GoalError as exc:
            ctx.emit(str(exc), L_ERR)
            return CommandResult.user_error("goal_failed", str(exc))
        ctx.emit(f"已解除锁定（模型恢复可修改/变更/关闭）：\n"
                 f"{G.describe(g, cfg=store.goal_cfg)}", L_OK)
        return CommandResult.ok_result()

    ctx.emit(f"未知子命令 {sub!r}\n{_USAGE}", L_ERR)
    return CommandResult.user_error("unknown_subcommand", "")
