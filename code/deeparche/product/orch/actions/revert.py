"""回滚域命令——`/sessions revert`（命令层；语义在 SessionBranchService）。

命令面唯一语法（零兼容，scope-first）：

    /sessions revert status
    /sessions revert undo [n|all]
    /sessions revert <context|both|files> event <user_event_id>
    /sessions revert <context|both|files> turn <n>
    /sessions revert <context|both|files> checkpoint <label>

scope 必须显式且在最前；旧 `event|turn|checkpoint <目标> <scope>` 顺序
不再解析（无 alias/双语法）。event 只接受 user turn start；
checkpoint 是保存点，与 user turn 标记独立。

回滚引擎/切点解析在 `product.orch.session_branch`（唯一领域入口）；
本模块只做参数解析、预览确认与展示。
"""

from __future__ import annotations

from deeparche.core.command_grammar import CommandResult, tokenize
from deeparche.product.orch.actions.base import (
    CommandContext,
    L_DIM,
    L_ERR,
    L_INFO,
    L_OK,
    L_WARN,
)
from deeparche.product.orch.actions.helpers import _replay_history
from deeparche.product.orch.revert import file_restore_status, undo_entry_error
from deeparche.product.orch.session_branch import (
    BRANCH_SCOPES,
    BranchPlanStale,
    BranchRevertFailed,
    BranchSessionInactive,
    BranchTargetError,
    SessionBranchService,
    abort_branch_plan,
)

#: 引擎持久化 scope → 中文说明（回退栈展示；栈里存的是引擎名）。
_SCOPE_UI = {"both": "文件+上下文", "context-only": "仅上下文",
             "files-only": "仅文件"}
#: 命令 scope → 中文说明（预览展示）。
_SCOPE_LABEL = {"both": "文件+上下文", "context": "仅上下文",
                "files": "仅文件"}


def _tokens(arg: str) -> list[str]:
    return [str(t.value) for t in tokenize(str(arg or ""))]


def _emit_usage(ctx: CommandContext) -> None:
    """`/sessions revert` 用法（无参/参数错误时展示；不执行回退）。"""
    ctx.emit("用法：/sessions revert status", L_DIM)
    ctx.emit("      /sessions revert undo [n|all]", L_DIM)
    ctx.emit("      /sessions revert <context|both|files> event "
             "<user_event_id>", L_DIM)
    ctx.emit("      /sessions revert <context|both|files> turn <n>", L_DIM)
    ctx.emit("      /sessions revert <context|both|files> checkpoint "
             "<label>（标签如 checkpoint-1，不是事件 id）", L_DIM)
    ctx.emit("  scope 必须显式且在最前：context=仅上下文；"
             "both=文件+上下文；files=仅文件", L_DIM)
    ctx.emit("  event=按 user turn start 切点（assistant/tool/control 不接受）；"
             "turn=按最近 n 个用户回合；checkpoint=保存点标签；"
             "undo=按栈条目 scope 撤销（缺省 1）", L_DIM)


def _emit_status(ctx: CommandContext) -> None:
    """只读显示回退栈（不读盘、不改 context/files）。"""
    stack = list(ctx.session.checkpoint.get("revert_stack") or [])
    if not stack:
        ctx.emit("回退栈：空（无可撤销回退；发新消息会使回退永久）", L_DIM)
        return
    ctx.emit(f"回退栈：{len(stack)} 条", L_INFO)
    for index, entry in enumerate(stack, 1):
        scope = str(entry.get("scope") or "")
        target_seq = int(entry.get("target_seq") or 0)
        target = ("空视图"
                  if entry.get("target_event_id") is None and target_seq == 0
                  else f"seq {target_seq}")
        files = len(entry.get("files") or [])
        _messages = entry.get("messages")
        messages = str(int(_messages)) if isinstance(_messages, int) else "?"
        _entry_error = undo_entry_error(entry)
        undoable = ("是" if scope in _SCOPE_UI and not _entry_error
                    else ("否（旧 schema）" if _entry_error else "否（scope 非法）"))
        ctx.emit(f"  #{index} scope={scope or '?'} target={target} "
                 f"files={files} messages={messages} undoable={undoable}",
                 L_INFO)
    top = stack[-1]
    top_scope = str(top.get("scope") or "")
    ctx.emit(f"下次撤销：/sessions revert undo 1 "
             f"（{_SCOPE_UI.get(top_scope, top_scope or '?')}）", L_DIM)


def _pending_revert(ctx: CommandContext, mode: str, target: str) -> CommandResult:
    """未激活会话（无 EventJournal）保持既有空会话拒绝语义。"""
    if mode == "event":
        ctx.emit("  回滚失败：当前会话尚未建立事件真源（EventJournal）；"
                 "请先开始对话", L_ERR)
        return CommandResult.user_error("revert_failed", "")
    if mode == "checkpoint":
        ctx.emit(f"  未找到检查点: {target}"
                 "（checkpoint 需要标签（如 checkpoint-1），不是事件 id）",
                 L_ERR)
        return CommandResult.user_error("not_found", "")
    from deeparche.product.orch.revert import TimelineIndex
    try:
        TimelineIndex.from_events(ctx.context.events).turn_targets(
            int(target) if str(target).isdigit() else 1)
    except ValueError as exc:
        ctx.emit(f"  {exc}", L_ERR)
        return CommandResult.user_error("revert_failed", str(exc))
    except Exception as exc:                        # noqa: BLE001
        ctx.emit(f"  {exc}", L_ERR)
        return CommandResult.user_error("revert_failed", "")
    ctx.emit("  回滚失败：当前会话尚未建立事件真源（EventJournal）", L_ERR)
    return CommandResult.user_error("revert_failed", "")


def _emit_preview(ctx: CommandContext, plan, scope: str,
                  depth: int) -> tuple[bool, bool]:
    """如实预览；返回 `(可执行, 文件恢复被阻止)`。

    - files-only：无文件且无快照覆盖 → 阻止并返回 user_error（0 兼容）；
    - files-only：完整轮次快照但 files 为空 → 无变更（不阻止）。
    """
    cut = plan.cut
    restore_hash = cut.restore_hash if cut.mode == "checkpoint" else None
    available, reason = file_restore_status(
        ctx.session.checkpoint, target_seq=int(cut.boundary_seq),
        head_seq=int(cut.branch_head_seq), restore_hash=restore_hash)
    blocked = scope == "files" and not cut.files
    ctx.emit(f"{'[预览]' if blocked else '[确认]'} 回退到 {cut.target_desc}"
             f"（scope={scope}：{_SCOPE_LABEL[scope]}）", L_WARN)
    if scope == "files":
        ctx.emit(f"  上下文：保持现状（不回退 {cut.messages} 条可见消息）", L_INFO)
    else:
        ctx.emit(f"  上下文：回退 {cut.messages} 条可见消息", L_INFO)
    if scope == "files" and not available and reason:
        ctx.emit("  文件：无法回滚（目标点无可用文件快照）", L_ERR)
        if reason:
            ctx.emit(f"    原因：{reason}", L_DIM)
        return False, True
    if not cut.files:
        ctx.emit("  文件：无变更" +
                 ("（工作区保持现状）" if scope == "context"
                  else ""), L_INFO)
    elif scope == "context":
        ctx.emit(f"  文件：**不回滚** {len(cut.files)} 个"
                 "（工作区保持现状）", L_INFO)
    elif available:
        ctx.emit(f"  文件：恢复 {len(cut.files)} 个", L_INFO)
    elif scope == "files":
        ctx.emit("  文件：无法回滚（目标点无可用文件快照）", L_ERR)
    else:
        ctx.emit(f"  文件：无法恢复 {len(cut.files)} 个"
                 "（目标点无可用文件快照）——仅回退上下文", L_WARN)
    for f in cut.files[:5]:
        ctx.emit(f"  - {f}", L_INFO)
    if len(cut.files) > 5:
        ctx.emit(f"  ... 等 {len(cut.files)} 个文件", L_INFO)
    if scope == "files" and not cut.files:
        ctx.emit("  无文件变更，上下文保持现状", L_DIM)
        return False, False
    ctx.emit(f"  可撤销：执行后栈 {depth} 条；"
             "发新消息前可 /sessions revert undo 撤销", L_DIM)
    if scope == "files":
        ctx.emit("  ⚠ 对话仍记着文件已改，而工作区已回滚——后续模型可能基于"
                 "旧记忆再改；本命令不做自动 resync", L_WARN)
    elif scope == "context":
        ctx.emit("  ⚠ 发新消息后对话永久丢弃；文件保持已改，之后不能经 "
                 "/sessions revert undo 撤销这批文件改动", L_WARN)
    else:
        ctx.emit("  ⚠ 发新消息后本次回退永久（/sessions revert undo 失效）",
                 L_WARN)
    return True, False


def _plan_depth(ctx: CommandContext, plan) -> int:
    stack = list(ctx.session.checkpoint.get("revert_stack") or [])
    actual = len(stack)
    if plan.scope != "files" or plan.cut.files:
        actual += int(plan.cut.count or 1)
    return actual


def cmd_sessions_revert(ctx: CommandContext, arg: str) -> CommandResult:
    """`/sessions revert` 命令入口（参数余下部分，不含 `/sessions revert`）。"""
    tokens = _tokens(arg)
    if not tokens:
        _emit_status(ctx)
        _emit_usage(ctx)
        return CommandResult.ok_result()
    mode = tokens[0].lower()
    rest = tokens[1:]
    if mode == "status":
        if rest:
            ctx.emit("  /sessions revert status 不接受参数", L_ERR)
            return CommandResult.user_error("unexpected_argument", "")
        _emit_status(ctx)
        return CommandResult.ok_result()
    if mode == "undo":
        return _cmd_undo(ctx, rest)
    if mode in ("event", "turn", "checkpoint"):
        ctx.emit("  scope 必须显式且在最前："
                 f"/sessions revert <context|both|files> {mode} <目标>", L_ERR)
        _emit_usage(ctx)
        return CommandResult.user_error("missing_value", "")
    if mode not in BRANCH_SCOPES:
        ctx.emit(f"  未知回退子命令：{mode}", L_ERR)
        _emit_usage(ctx)
        return CommandResult.user_error("unexpected_argument", "")
    scope = mode
    if not rest:
        ctx.emit("  目标类型必须显式：event|turn|checkpoint（scope 之后）",
                 L_ERR)
        _emit_usage(ctx)
        return CommandResult.user_error("missing_value", "")
    selector = rest[0].lower()
    if selector not in ("event", "turn", "checkpoint"):
        ctx.emit("  目标类型必须显式：event|turn|checkpoint"
                 f"（收到 {rest[0]!r}）", L_ERR)
        _emit_usage(ctx)
        return CommandResult.user_error("unexpected_argument", "")
    if len(rest) < 2:
        ctx.emit("  目标值必填：event_id / 轮数 / 检查点标签", L_ERR)
        _emit_usage(ctx)
        return CommandResult.user_error("missing_value", "")
    if len(rest) > 2:
        ctx.emit("  参数过多：/sessions revert <context|both|files> "
                 f"{selector} <目标>", L_ERR)
        _emit_usage(ctx)
        return CommandResult.user_error("unexpected_argument", "")
    target = rest[1]
    service = SessionBranchService(ctx)
    if getattr(ctx.context, "event_journal", None) is None:
        return _pending_revert(ctx, selector, target)
    try:
        if selector == "event":
            plan = service.plan_revert_event(
                service.session_ref, target, scope)
        elif selector == "turn":
            if not str(target).isdigit():
                raise BranchRevertFailed(
                    f"轮数必须是 >= 1 的整数（收到 {target!r}）")
            plan = service.plan_revert_turn(
                service.session_ref, int(target), scope)
        else:
            plan = service.plan_revert_checkpoint(
                service.session_ref, target, scope)
    except BranchTargetError as exc:
        ctx.emit(f"  {exc}", L_ERR)
        return CommandResult.user_error(exc.code, str(exc))
    except BranchSessionInactive as exc:
        ctx.emit(f"  {exc}", L_ERR)
        return CommandResult.user_error("revert_failed", str(exc))
    except KeyError:
        ctx.emit(f"  未找到检查点: {target}"
                 "（checkpoint 需要标签（如 checkpoint-1），不是事件 id）",
                 L_ERR)
        return CommandResult.user_error("not_found", "")
    except (BranchRevertFailed, ValueError) as exc:
        ctx.emit(f"  {exc}", L_ERR)
        return CommandResult.user_error("revert_failed", str(exc))
    except Exception as exc:                        # noqa: BLE001
        ctx.emit(f"  回滚失败：{exc}", L_ERR)
        return CommandResult.internal_error("timeline_unavailable", str(exc))

    # 执行后栈深度（计算口径与 plan 同源）。
    try:
        depth = _plan_depth(ctx, plan)
        preview_ok, blocked_error = _emit_preview(ctx, plan, scope, depth)
    except BaseException:
        abort_branch_plan(plan)
        raise
    if not preview_ok:
        # PLAN-000455 T3：预览取消/不执行路径必须 abort（释放 reservation）。
        abort_branch_plan(plan)
        if blocked_error:
            return CommandResult.user_error(
                "revert_failed", "目标点无可用文件快照，无法回滚文件")
        return CommandResult.ok_result()
    try:
        confirmed = bool(ctx.confirm(f"回退到 {plan.cut.target_desc}？"))
    except BaseException:
        abort_branch_plan(plan)
        raise
    if not confirmed:
        abort_branch_plan(plan)
        ctx.emit("  已取消回滚", L_DIM)
        return CommandResult.ok_result()
    try:
        try:
            result = service.commit_revert(plan)
        finally:
            # commit 正常/异常都会释放；abort 幂等兜底异常窗口。
            abort_branch_plan(plan)
    except BranchPlanStale as exc:
        ctx.emit(f"  回滚失败：{exc}", L_ERR)
        return CommandResult.user_error("stale_view_epoch", str(exc))
    except BranchTargetError as exc:
        ctx.emit(f"  {exc}", L_ERR)
        return CommandResult.user_error(exc.code, str(exc))
    except (BranchRevertFailed, ValueError, KeyError) as exc:
        ctx.emit(f"  {exc}", L_ERR)
        return CommandResult.user_error("revert_failed", "")
    except Exception as exc:                        # noqa: BLE001
        ctx.emit(f"  回滚失败：{exc}", L_ERR)
        return CommandResult.internal_error("revert_failed", str(exc))

    if scope == "files":
        if result.files_restored:
            ctx.emit("  已回滚文件——**对话未改动**（分析/结论全部保留；"
                     "/sessions revert undo 可恢复文件）", L_OK)
            ctx.emit(f"  文件已逐轮回滚: {len(result.files_restored)} 个文件"
                     "（/sessions revert undo 逐轮可恢复）", L_OK)
        else:
            ctx.emit("  无文件变更，上下文保持现状", L_DIM)
        if result.files_skipped:
            ctx.emit(f"  ⚠ 保留 {len(result.files_skipped)} 个文件未回退"
                     "（从未进入过快照——删除会丢数据，已保留现状）", L_WARN)
        return CommandResult.ok_result()

    ctx.emit(f"  已回退到 {plan.cut.target_desc}"
             f"（丢弃 {result.messages_discarded} 条消息；"
             "发新消息使回滚永久）", L_OK)
    _dialogue_only = ("无文件变更，只回退对话"
                      "（/sessions revert undo 可恢复）")
    if scope == "context":
        if plan.cut.files:
            ctx.emit(f"  未回滚 {len(plan.cut.files)} 个文件——"
                     "工作区保持现状（仅回退对话；"
                     "/sessions revert undo 只恢复对话）", L_OK)
        else:
            ctx.emit(f"  {_dialogue_only}", L_DIM)
        ctx.emit("  （工作区未改动——文件保持现状）", L_DIM)
    elif plan.cut.files and result.files_restored:
        ctx.emit(f"  文件已逐轮回滚: {len(result.files_restored)} 个文件"
                 "（/sessions revert undo 逐轮可恢复）", L_OK)
    elif plan.cut.files:
        ctx.emit("  无可用文件快照，仅回退对话（对齐 Kilo 语义）", L_WARN)
    else:
        ctx.emit(f"  {_dialogue_only}", L_DIM)
    if result.files_skipped:
        ctx.emit(f"  ⚠ 保留 {len(result.files_skipped)} 个文件未回退"
                 "（从未进入过快照——删除会丢数据，已保留现状）", L_WARN)
    _replay_history(ctx)
    return CommandResult.ok_result()


def _cmd_undo(ctx: CommandContext, rest: list[str]) -> CommandResult:
    if len(rest) > 1:
        ctx.emit("  /sessions revert undo [n|all]：最多一个参数", L_ERR)
        return CommandResult.user_error("unexpected_argument", "")
    raw = (rest[0] if rest else "").strip().lower()
    if not raw:
        steps: int | str = 1
    elif raw == "all":
        steps = "all"
    elif raw.isdigit() and int(raw) >= 1:
        steps = int(raw)
    else:
        ctx.emit("  次数必须是 >= 1 的整数或 all（缺省 = 1）", L_ERR)
        return CommandResult.user_error("invalid_argument", "")
    stack = list(ctx.session.checkpoint.get("revert_stack") or [])
    if not stack:
        ctx.emit("  没有可撤销的回退（发新消息后回退即永久化）", L_DIM)
        return CommandResult.ok_result()
    n = len(stack) if steps == "all" else min(int(steps), len(stack))
    popped = stack[-n:]
    scopes: set[str] = set()
    for entry in popped:
        scope = str(entry.get("scope") or "")
        if scope not in _SCOPE_UI:
            ctx.emit(f"  撤销失败：回退栈条目 scope 非法: {scope!r}", L_ERR)
            return CommandResult.internal_error("undo_failed", "invalid_scope")
        _entry_error = undo_entry_error(entry)
        if _entry_error:
            ctx.emit(f"  撤销失败：{_entry_error}", L_ERR)
            return CommandResult.internal_error("undo_failed", _entry_error)
        scopes.add(scope)
    context_changing = any(s in ("both", "context-only") for s in scopes)
    file_entries = [e for e in popped
                    if str(e.get("scope") or "") in ("both", "files-only")
                    and e.get("hash") and e.get("files")]
    restore_files = list(dict.fromkeys(
        f for e in file_entries for f in (e.get("files") or [])))
    context_messages = sum(
        int(e.get("messages") or 0) for e in popped
        if str(e.get("scope") or "") in ("both", "context-only"))
    from deeparche.product.orch.revert import undo_head as _undo_head
    head_id, head_seq = _undo_head(ctx.session.checkpoint, n)
    ctx.emit(f"[预览] 撤销最近 {n} 次回退"
             f"（scope={','.join(sorted(scopes))}）", L_WARN)
    if context_changing:
        head_desc = "空视图" if head_id is None else f"seq {int(head_seq or 0)}"
        ctx.emit(f"  上下文：恢复到 {head_desc}"
                 f"（恢复 {context_messages} 条可见消息）", L_INFO)
    else:
        ctx.emit("  上下文：保持现状（本次撤销均为 files-only；"
                 "不写分支、不清窗口、不 replay 上下文）", L_INFO)
    if restore_files:
        ctx.emit(f"  文件：恢复 {len(restore_files)} 个", L_INFO)
        for f in restore_files[:5]:
            ctx.emit(f"  - {f}", L_INFO)
        if len(restore_files) > 5:
            ctx.emit(f"  ... 等 {len(restore_files)} 个文件", L_INFO)
    else:
        ctx.emit("  文件：无变更", L_INFO)
    ctx.emit(f"  可撤销边界：撤销后剩余 {len(stack) - n} 条；"
             "发新消息后全部永久", L_DIM)
    if context_changing:
        ctx.emit("  ⚠ 发新消息后本次撤销不可再重做（栈随回合 finalize 清空）",
                 L_WARN)
    else:
        ctx.emit("  ⚠ 上下文仍是回退后的状态，文件与对话可能不一致"
                 "（本命令不做自动 resync）", L_WARN)
    if not ctx.confirm(f"撤销最近 {n} 次回退？"):
        ctx.emit("  已取消撤销", L_DIM)
        return CommandResult.ok_result()
    service = SessionBranchService(ctx)
    try:
        result = service.undo_revert(service.session_ref, steps)
    except BranchSessionInactive as exc:
        ctx.emit(f"  撤销失败：{exc}", L_ERR)
        return CommandResult.internal_error("timeline_unavailable", str(exc))
    except Exception as exc:                        # noqa: BLE001
        ctx.emit(f"  撤销失败：{exc}", L_ERR)
        return CommandResult.internal_error("undo_failed", str(exc))
    if result.files_restored:
        ctx.emit(f"  已撤销文件回退: 恢复 {len(result.files_restored)} 个文件",
                 L_OK)
    ctx.emit(f"  已撤销 {n} 次回退（剩余可撤销 {result.undo_depth} 次）",
             L_OK)
    if context_changing:
        _replay_history(ctx)
    else:
        ctx.emit("  （仅恢复文件——对话/窗口未改动）", L_DIM)
    return CommandResult.ok_result()


__all__ = ["cmd_sessions_revert"]
