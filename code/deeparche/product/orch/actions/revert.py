"""回滚域命令——/revert 层级（status/both/context/files/undo）。

S3 2026-09-12 自 actions.py 拆分（产品编排·按域单源）；回滚引擎在
product.orch.revert / checkpoint——本模块只做命令语义与确认预览。
"""

from __future__ import annotations

from deeparche.core.command_grammar import CommandResult
from deeparche.product.orch.actions.base import (
    CommandContext,
    L_OK,
    L_WARN,
    L_ERR,
    L_DIM,
    L_INFO,
    current_events,
    rebind_loop_components,
    save_session,
)
from deeparche.product.orch.actions.helpers import _replay_history

#: `/revert` 显式子命令（**模式是第一 token**；target / n 是第二 token）。
#: 2026-12-01 用户裁定：删除旧 flag（`--context-only` / `--files-only`）
#: 与独立 `/revert-undo`——零兼容，不做 alias。
#: CLI 模式 → 引擎 scope（栈条目持久化沿用引擎名）。
_MODE_SCOPES = {"both": "both", "context": "context-only",
                "files": "files-only"}

#: scope → 中文说明（预览/状态共用的展示单源）。
_SCOPE_UI = {"both": "文件+上下文", "context-only": "仅上下文",
             "files-only": "仅文件"}


def _emit_usage(ctx: CommandContext) -> None:
    """`/revert` 用法（无参/未知模式时展示；不执行回退）。"""
    ctx.emit("用法：/revert status | /revert both [n|检查点] | "
             "/revert context [n|检查点] | /revert files [n|检查点] | "
             "/revert undo [n]", L_DIM)
    ctx.emit("  both=文件+上下文；context=仅上下文；files=仅文件；"
             "undo=按栈条目 scope 撤销（默认 1）", L_DIM)


def _emit_status(ctx: CommandContext) -> None:
    """只读显示回退栈（不读盘、不改 context/files）。

    栈条目字段（当前 schema）：scope / target_seq / files / messages。
    `messages` = 该次回退当时丢弃的可见消息数（files-only 恒 0）。
    """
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
        undoable = "是" if scope in _SCOPE_UI else "否（scope 非法）"
        ctx.emit(f"  #{index} scope={scope or '?'} target={target} "
                 f"files={files} messages={messages} undoable={undoable}",
                 L_INFO)
    top = stack[-1]
    top_scope = str(top.get("scope") or "")
    ctx.emit(f"下次撤销：/revert undo 1 "
             f"（{_SCOPE_UI.get(top_scope, top_scope or '?')}）", L_DIM)


def _emit_step_result(ctx: CommandContext, *, files: list[str],
                      hash_: str | None, skipped: list[str],
                      scope: str) -> None:
    """如实陈述一步回滚的结果（哪一边做了、哪些文件没恢复）。"""
    if scope == "context-only":
        if files:
            ctx.emit(f"  未回滚 {len(files)} 个文件——工作区保持现状"
                     "（仅回退对话；/revert undo 只恢复对话）", L_OK)
        else:
            ctx.emit("  无文件变更，只回退对话（/revert undo 可恢复）", L_DIM)
    elif files:
        if hash_:
            ctx.emit("  文件已回滚（/revert undo 可恢复）", L_OK)
        else:
            _reason = str(getattr(
                ctx.components, "snapshot_unavailable_reason", "") or "")
            if scope == "files-only":
                ctx.emit("  无法回滚文件（无可用快照）；上下文保持现状",
                         L_WARN)
            elif _reason:
                ctx.emit(f"  无可用文件快照（{_reason}），仅回退对话",
                         L_WARN)
            else:
                ctx.emit("  无可用文件快照，仅回退对话（对齐 Kilo 语义）",
                         L_WARN)
    elif scope == "files-only":
        ctx.emit("  无文件变更，上下文保持现状（/revert undo 可恢复）", L_DIM)
    else:
        ctx.emit("  无文件变更，只回退对话（/revert undo 可恢复）", L_DIM)
    if skipped:
        ctx.emit(f"  ⚠ 保留 {len(skipped)} 个文件未回退"
                 "（从未进入过快照——删除会丢数据，已保留现状）", L_WARN)
        for f in skipped[:5]:
            ctx.emit(f"  - {f}", L_INFO)


def _timeline(ctx: CommandContext):
    """回滚坐标源：EventJournal 流式索引（无 journal = 纯内存事件）。

    Phase 4a：`/revert` 目标解析不再 `list(ctx.context.events)`、不再全量
    DisplayProjector——统一走 `TimelineIndex`。先 flush 保证日志含本轮事件。
    """
    from deeparche.product.orch.revert import TimelineIndex

    journal = getattr(ctx.context, "event_journal", None)
    if journal is not None:
        ctx.context.flush_event_journal()
        return TimelineIndex.from_events(journal.iter_events()), journal
    return TimelineIndex.from_events(ctx.context.events), None


def _in_place_ok(context, target_id: str | None, target_seq: int) -> bool:
    """目标能否直接在当前 Context 上 apply_revert（不重建全量）。

    - 目标为空视图 ⇒ 总是可以；
    - 当前 Context 无窗口（全量/显式全量分支）⇒ 目标事件在内存即可；
    - 有窗口 ⇒ 只允许 `target_seq >= through_seq`（窗口边界及之后）——
      窗口之前的目标必须用 prior window 重建，否则会混入/缺失折叠历史。
    """
    if target_id is None:
        return True
    ids = {str(getattr(ev, "event_id", "") or "")
           for ev in context.events}
    if str(target_id) not in ids:
        return False
    boundary = getattr(context, "window_boundary_seq", None)
    if boundary is None:
        return True
    return int(target_seq) >= int(boundary)


def _build_branch_context(ctx: CommandContext, journal, target_seq: int):
    """用 prior window + through..target 构造分支 Context（不 apply、不落盘）。

    分支只承接目标分支事件：旧窗口之后的 summary/compaction 不会进入。
    无 prior window 时 `load_window_at` 显式返回全量分支（branch_full=True）。
    """
    from deeparche.core.context import ContextManager

    store = getattr(ctx, "session_mgr", None)
    loader = getattr(store, "load_window_at", None)
    if not callable(loader):
        raise RuntimeError(
            "会话存储不支持跨窗口回滚（缺少 FileSessionStore.load_window_at）")
    sid = str(getattr(ctx, "current_session_id", "") or "")
    loaded = loader(sid, int(target_seq))
    if loaded is None:
        raise RuntimeError(f"目标分支加载失败：会话事件不存在（{sid}）")
    events = list(loaded.get("events") or [])
    # usage ledger 是成本投影（非模型字节）：合并会话 checkpoint 与当前
    # Context，交由 `from_branch` 按分支窗口裁剪——与既有回滚的“成本历史
    # 不因可见性回退而丢失”语义保持一致。
    ledger = dict(getattr(ctx.session, "checkpoint", {}).get(
        "usage_ledger") or {})
    ledger.update(ctx.context.export_usage())
    context = ContextManager.from_branch(
        ctx.context.system_message, events,
        next_seq=int(loaded.get("next_seq") or 0),
        usage_ledger=ledger,
        spec=getattr(ctx.context, "spec", None),
        cleanup=getattr(ctx.context, "cleanup_settings", None),
        persistent=ctx.context.list_persistent())
    if journal is not None:
        context.attach_event_journal(journal, sync=False)
    return context, loaded


def _swap_context(ctx: CommandContext, context, journal) -> None:
    """把命令上下文切到分支 Context（既有 bind/rebind 机制）。"""
    old = ctx.context
    loop = ctx.loop
    bind = getattr(loop, "bind_context", None)
    if callable(bind):
        bind(context)
    else:                                   # 旧 loop/测试替身：保留最小接线
        loop.context = context
    ctx.context = context
    rebind_loop_components(ctx.components, loop, context)
    # 同一会话的审批/工具宿主不重建；只把 service 的 context 指到分支。
    port = getattr(old, "approval_port", None)
    if port is not None:
        context.approval_port = port
        if getattr(port, "context", None) is old:
            port.context = context
    if hasattr(old, "_approval_pending"):
        setattr(context, "_approval_pending",
                getattr(old, "_approval_pending"))
    if hasattr(old, "tool_host"):
        setattr(context, "tool_host", getattr(old, "tool_host"))
    scope = getattr(ctx, "scope", None)
    if scope is not None:
        try:
            scope.own("context", context)
            scope.own("loop", loop)
        except Exception:               # noqa: BLE001 —— 已关闭 scope 不阻断回滚
            pass
    if journal is not None and old.event_journal is journal:
        old.detach_event_journal()


def _prepare_context_revert(ctx: CommandContext, journal, target_id: str | None,
                            target_seq: int) -> dict:
    """回滚**前**预检：在文件回滚之前确定目标分支（失败不产生半套改动）。"""
    if _in_place_ok(ctx.context, target_id, target_seq):
        return {"kind": "inplace", "context": None, "loaded": None}
    context, loaded = _build_branch_context(ctx, journal, target_seq)
    ids = {str(getattr(ev, "event_id", "") or "")
           for ev in context.events}
    if str(target_id) not in ids:
        raise ValueError(f"回滚目标不在目标分支中: {target_id}")
    return {"kind": "branch", "context": context, "loaded": loaded}


def _source_window_id(context) -> str | None:
    """回滚发生时活动窗口（None = 当前是非窗口模型状态）。"""
    window = getattr(context, "context_window", None)
    return str(window.window_id) if window is not None else None


def _commit_context_revert(ctx: CommandContext, journal, plan: dict,
                           target_id: str | None, *, reason: str,
                           target_seq: int,
                           branch_head_event_id: str | None) -> None:
    """B3：一次 `sys_branch` append 同时提交回滚与分支坐标。"""
    from deeparche.orch.transcript import DisplayProjector, turn_dicts

    if plan["kind"] == "branch":
        context = plan["context"]
        source_window_id = _source_window_id(context)
        context.apply_branch_revert(
            target_id, target_seq=int(target_seq),
            source_window_id=source_window_id,
            branch_head_event_id=branch_head_event_id, reason=reason)
        _swap_context(ctx, context, journal)
    else:
        source_window_id = _source_window_id(ctx.context)
        ctx.context.apply_branch_revert(
            target_id, target_seq=int(target_seq),
            source_window_id=source_window_id,
            branch_head_event_id=branch_head_event_id, reason=reason)
    # 只投影当前 ContextWindow（分支重建后 = 目标分支）；不读 journal 全量。
    ctx.messages_log[:] = turn_dicts(
        DisplayProjector.project(current_events(ctx)))


def cmd_revert(ctx: CommandContext, arg: str) -> CommandResult:
    """/revert 层级命令：status | both | context | files | undo。

    根 `/revert` 无参只显示栈状态与用法（**不执行回退**）。
    模式是第一 token，target / n 是第二 token；target 缺省 1。

    T4：目标**只从 EventLog 取**（`event_id`/`seq`）——不再用消息索引；
    Phase 4a：目标解析走 TimelineIndex；目标在窗口前时用
    `FileSessionStore.load_window_at` 构造目标分支上下文。
    P1-1/P1-2：回滚后追加 durable `sys_branch` 坐标（save_session 立即落盘）。
    """
    from deeparche.product.orch.revert import (
        resolve_checkpoint_target as revert_resolve_checkpoint_target,
        restorable_snapshot as revert_restorable_snapshot,
        revert_checkpoint as revert_revert_checkpoint,
        revert_turns as revert_revert_turns,
        segment_files as revert_segment_files,
    )

    tokens = arg.split()
    if not tokens:
        _emit_status(ctx)
        _emit_usage(ctx)
        return CommandResult.ok_result()
    mode = tokens[0].lower()
    if mode == "status":
        if len(tokens) > 1:
            ctx.emit("  /revert status 不接受参数", L_ERR)
            return CommandResult.user_error("unexpected_argument", "")
        _emit_status(ctx)
        return CommandResult.ok_result()
    if mode == "undo":
        if len(tokens) > 2:
            ctx.emit("  /revert undo [n]：最多一个次数参数", L_ERR)
            return CommandResult.user_error("unexpected_argument", "")
        return _cmd_revert_undo(ctx, tokens[1] if len(tokens) > 1 else "")
    scope = _MODE_SCOPES.get(mode)
    if scope is None:
        ctx.emit(f"  未知子命令：{tokens[0]}"
                 "（旧 --context-only/--files-only 已移除）", L_ERR)
        _emit_usage(ctx)
        return CommandResult.user_error("unexpected_argument", "")
    if len(tokens) > 2:
        ctx.emit("  /revert <模式> [n|检查点]：最多一个目标参数", L_ERR)
        return CommandResult.user_error("unexpected_argument", "")
    a = tokens[1].strip() if len(tokens) > 1 else "1"
    try:
        timeline, journal = _timeline(ctx)
    except Exception as exc:  # noqa: BLE001 —— 目标坐标不可得：可见失败
        ctx.emit(f"  回滚失败：事件时间线不可读（{exc}）", L_ERR)
        return CommandResult.internal_error("timeline_unavailable", str(exc))
    try:
        _repo_available = getattr(ctx.components, "checkpoint", None) is not None
        if a and not a.isdigit():
            resolved = revert_resolve_checkpoint_target(
                timeline, ctx.session.checkpoint, a)
            target_desc = f"检查点 {a}"
            target_seq = resolved["target_seq"]
            head_seq = resolved["head_seq"]
            head_id = resolved["head_event_id"]
            final_target = resolved["target_event_id"]
            _restore_hash = resolved["hash"] or None
        else:
            n = int(a) if a else 1
            targets = timeline.turn_targets(n)
            target_desc = f"{n} 轮（用户消息前）"
            target_seq = targets[-1]["target_seq"]
            head_seq = targets[0]["branch_head_seq"]
            head_id = targets[0]["branch_head_event_id"]
            final_target = targets[-1]["target_event_id"]
            _restore_hash = None
        # 能力前置（RES-103/F1）：no-hash = 目标点没有**可用**文件快照 hash，
        # 而不是"整个会话没有任何快照"。与 `_apply_step` 共用同一判定。
        has_hash = bool(_repo_available and revert_restorable_snapshot(
            ctx.session.checkpoint, int(target_seq), _restore_hash))
    except ValueError as exc:
        # 0 轮 / 回退轮数超过现有轮次 = 用户状态错误（exit2），batch 继续。
        ctx.emit(f"  {exc}", L_ERR)
        return CommandResult.user_error("revert_failed", str(exc))
    except KeyError:
        ctx.emit(f"  未找到检查点: {a}", L_ERR)
        return CommandResult.user_error("not_found", "")

    # 确认预览：上下文/文件两侧后果 + scope + 可撤销边界 + 风险（分别展示）
    files = revert_segment_files(
        ctx.session.checkpoint, target_seq, head_seq,
        None if journal is not None else ctx.context.events,
        journal=journal)
    discarded = timeline.visible_after(target_seq)
    _files_only_blocked = scope == "files-only" and (not files or not has_hash)
    ctx.emit(f"{'[预览]' if _files_only_blocked else '[确认]'} 回退到 {target_desc}"
             f"（scope={mode}：{_SCOPE_UI[scope]}）", L_WARN)
    if scope == "files-only":
        ctx.emit(f"  上下文：保持现状（不回退 {discarded} 条可见消息）", L_INFO)
    else:
        ctx.emit(f"  上下文：回退 {discarded} 条可见消息", L_INFO)
    if not files:
        if scope == "context-only":
            ctx.emit("  文件：无变更（工作区保持现状）", L_INFO)
        else:
            ctx.emit("  文件：无变更", L_INFO)
    elif scope == "context-only":
        ctx.emit(f"  文件：**不回滚** {len(files)} 个（工作区保持现状）", L_INFO)
    elif has_hash:
        ctx.emit(f"  文件：恢复 {len(files)} 个", L_INFO)
    elif scope == "files-only":
        ctx.emit("  文件：无法回滚（目标点无可用文件快照）", L_ERR)
    else:
        ctx.emit(f"  文件：无法恢复 {len(files)} 个"
                 "（目标点无可用文件快照）——仅回退上下文", L_WARN)
    for f in files[:5]:
        ctx.emit(f"  - {f}", L_INFO)
    if len(files) > 5:
        ctx.emit(f"  ... 等 {len(files)} 个文件", L_INFO)
    # files-only：无文件可回滚 ⇒ 无变更，不压栈、不生成空 undo 条目。
    if scope == "files-only" and not files:
        ctx.emit("  无文件变更，上下文保持现状", L_DIM)
        return CommandResult.ok_result()
    # files-only：有文件但目标点无可用快照 ⇒ confirm 前可见失败，零副作用。
    if scope == "files-only" and not has_hash:
        ctx.emit("  未做任何改动（不压栈、不生成空 undo 条目）", L_DIM)
        return CommandResult.user_error(
            "revert_failed", "目标点无可用文件快照，无法回滚文件")
    _depth = len(ctx.session.checkpoint.get("revert_stack") or [])
    _depth += 1 if (a and not a.isdigit()) else n
    ctx.emit(f"  可撤销：执行后栈 {_depth} 条；发新消息前可 /revert undo 撤销",
             L_DIM)
    if scope == "files-only":
        ctx.emit("  ⚠ 对话仍记着文件已改，而工作区已回滚——后续模型可能基于"
                 "旧记忆再改；本命令不做自动 resync", L_WARN)
    elif scope == "context-only":
        ctx.emit("  ⚠ 发新消息后对话永久丢弃；文件保持已改，之后不能经 "
                 "/revert undo 撤销这批文件改动", L_WARN)
    else:
        ctx.emit("  ⚠ 发新消息后本次回退永久（/revert undo 失效）", L_WARN)
    if not ctx.confirm(f"回退到 {target_desc}？"):
        ctx.emit("  已取消回滚", L_DIM)
        return CommandResult.ok_result()

    # 回滚前预检目标分支（失败时文件尚未改动——不产生半套回滚）。
    plan: dict | None = None
    if scope != "files-only":
        try:
            plan = _prepare_context_revert(
                ctx, journal, final_target, int(target_seq))
        except ValueError as exc:
            # 目标不在目标分支 = 目标不存在（用户状态错误；batch 继续）。
            ctx.emit(f"  回滚失败：{exc}", L_ERR)
            return CommandResult.user_error("revert_failed", str(exc))
        except Exception as exc:  # noqa: BLE001 —— 分支不可确定：可见失败
            ctx.emit(f"  回滚失败：{exc}", L_ERR)
            return CommandResult.internal_error("revert_failed", str(exc))

    # 执行（文件回退 + 软回退压栈，引擎负责；坐标 = event_id/seq）
    rolled_files: list[str] = []
    try:
        if a and not a.isdigit():
            step = revert_revert_checkpoint(
                timeline, ctx.session.checkpoint, ctx.components, a,
                scope=scope, journal=journal)
            final_target = None if scope == "files-only" else step.target_event_id
            if step.hash:
                rolled_files = list(step.files)
            _emit_step_result(ctx, files=step.files, hash_=step.hash,
                              skipped=step.skipped, scope=scope)
        else:
            steps, all_files, final_target = revert_revert_turns(
                timeline, ctx.session.checkpoint, ctx.components, n,
                scope=scope, journal=journal)
            rolled_files = list(dict.fromkeys(
                f for s in steps if s.hash for f in s.files))
            missing = [s for s in steps if s.files and not s.hash]
            if scope == "context-only":
                if all_files:
                    ctx.emit(f"  未回滚 {len(all_files)} 个文件——工作区保持现状"
                             "（仅回退对话；/revert undo 只恢复对话）", L_OK)
                else:
                    ctx.emit("  无文件变更，只回退对话（/revert undo 可恢复）", L_DIM)
            elif all_files:
                for s in missing:
                    if scope == "files-only":
                        ctx.emit("  无法回滚文件（无可用快照）；上下文保持现状",
                                 L_WARN)
                    else:
                        ctx.emit(f"  无可用文件快照（轮 seq {s.target_seq}），"
                                 "该轮仅回退对话（Kilo 同语义）", L_WARN)
                if not missing:
                    ctx.emit(f"  文件已逐轮回滚: {len(all_files)} 个文件"
                             "（/revert undo 逐轮可恢复）", L_OK)
            elif scope == "files-only":
                ctx.emit("  无文件变更，上下文保持现状（/revert undo 可恢复）",
                         L_DIM)
            else:
                ctx.emit("  无文件变更，只回退对话（/revert undo 可恢复）", L_DIM)
            _skipped = [f for s in steps for f in s.skipped]
            if _skipped:
                ctx.emit(f"  ⚠ 保留 {len(_skipped)} 个文件未回退"
                         "（从未进入过快照——删除会丢数据，已保留现状）", L_WARN)
                for f in _skipped[:5]:
                    ctx.emit(f"  - {f}", L_INFO)
    except (ValueError, KeyError) as exc:
        ctx.emit(f"  {exc}", L_ERR)
        return CommandResult.user_error("revert_failed", "")

    # `files`：**不动对话**（用户要保留分析/经验）——引擎已把栈条目记成
    # 当前视图头（对话不变）⇒ 之后 finalize 也不会把要保留的对话当截断。
    if scope == "files-only":
        save_session(ctx)
        if rolled_files:
            ctx.emit("  已回滚文件——**对话未改动**（分析/结论全部保留；"
                     "/revert undo 可恢复文件）", L_OK)
        else:
            ctx.emit("  无文件变更，上下文保持现状", L_DIM)
        return CommandResult.ok_result()
    # 软回退：只追加单条 sys_branch（target_event_id + 分支坐标）；事件是
    # 唯一可见性权威（B3）。

    # 目标在窗口前 ⇒ 已预检的分支 Context 接管写前日志（seq 续全局时间线）。
    _commit_context_revert(
        ctx, journal, plan, final_target, reason="revert",
        target_seq=int(target_seq), branch_head_event_id=head_id)
    save_session(ctx)
    ctx.emit(f"  已回退到 {target_desc}（丢弃 {discarded} 条消息；"
             "发新消息使回滚永久）", L_OK)
    if scope == "context-only":
        ctx.emit("  （工作区未改动——文件保持现状）", L_DIM)
    _replay_history(ctx)
    return CommandResult.ok_result()


def _cmd_revert_undo(ctx: CommandContext, arg: str) -> CommandResult:
    """/revert undo [n] —— 撤销最近 n 次回滚（按栈条目 scope 恢复）。

    T4：undo = 单条 `sys_branch(branch_head_event_id)`（回到该次回滚**之前**
    的视图头）；仅**发新消息前**可用——新消息会 finalize（清栈）使回滚永久。
    Phase 4a：undo 目标同样走 TimelineIndex/分支 Context（窗口前目标不混入
    旧窗口之后的 summary/compaction）。
    B3：undo 与 revert 同一条单事件路径，reason=undo；不写 sys_revert。
    2026-12-01：预览后经 ctx.confirm；取消时零文件/零上下文修改。
    """
    from deeparche.product.orch.revert import (
        undo as revert_undo, undo_head as revert_undo_head)

    a = arg.strip()
    if not a:
        n = 1
    elif a.isdigit():
        n = int(a)
    else:
        ctx.emit("  次数必须是 >= 1 的整数（缺省 = 1）", L_ERR)
        return CommandResult.user_error("invalid_argument", "")
    if n < 1:
        ctx.emit("  次数必须 >= 1", L_ERR)
        return CommandResult.user_error("invalid_argument", "")
    stack = list(ctx.session.checkpoint.get("revert_stack") or [])
    if not stack:
        ctx.emit("  没有可撤销的回退（发新消息后回退即永久化）", L_DIM)
        return CommandResult.ok_result()
    n = min(n, len(stack))
    popped = stack[-n:]
    scopes: set[str] = set()
    for entry in popped:
        scope = str(entry.get("scope") or "")
        if scope not in _SCOPE_UI:
            ctx.emit(f"  撤销失败：回退栈条目 scope 非法: {scope!r}", L_ERR)
            return CommandResult.internal_error("undo_failed", "invalid_scope")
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
    pre_head = stack[-1].get("target_event_id")
    head_id, head_seq = revert_undo_head(ctx.session.checkpoint, n)

    # 预览：上下文/文件两侧后果 + scope + 可撤销边界 + 风险（分别展示）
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

    plan: dict | None = None
    journal = None
    if context_changing:
        try:
            timeline, journal = _timeline(ctx)
        except Exception as exc:  # noqa: BLE001
            ctx.emit(f"  撤销失败：事件时间线不可读（{exc}）", L_ERR)
            return CommandResult.internal_error("timeline_unavailable", str(exc))
        if head_id is not None and not head_seq:
            head_seq = int(timeline.seq_of(head_id) or 0)
        try:
            plan = _prepare_context_revert(
                ctx, journal, head_id, int(head_seq or 0))
        except Exception as exc:  # noqa: BLE001
            ctx.emit(f"  撤销失败：{exc}", L_ERR)
            return CommandResult.internal_error("undo_failed", str(exc))
    try:
        head, restored = revert_undo(ctx.session.checkpoint, ctx.components, n)
    except Exception as exc:  # noqa: BLE001
        ctx.emit(f"  撤销失败：{exc}", L_ERR)
        return CommandResult.internal_error("undo_failed", str(exc))
    if restored:
        ctx.emit(f"  已撤销文件回退: 恢复 {len(restored)} 个文件", L_OK)
    if context_changing:
        # 撤销回退 = 事件时间线上的 sys_branch（回到 branch head）；
        # 不回读 messages_log。files-only 条目不改上下文 ⇒ 本块整体跳过。
        _commit_context_revert(
            ctx, journal, plan, head, reason="undo",
            target_seq=int(head_seq or 0), branch_head_event_id=pre_head)
    save_session(ctx)
    remaining = len(ctx.session.checkpoint.get("revert_stack") or [])
    ctx.emit(f"  已撤销 {n} 次回退（剩余可撤销 {remaining} 次）", L_OK)
    if context_changing:
        _replay_history(ctx)
    else:
        ctx.emit("  （仅恢复文件——对话/窗口未改动）", L_DIM)
    return CommandResult.ok_result()
