"""会话域命令——保存/列表/成本/命名/压缩/配置/检查点/分叉/新建/diff。

S3 2026-09-12 自 actions.py 拆分（产品编排·按域单源）；handler 签名
统一 (ctx: CommandContext, arg: str)——展示层只做分发 + 渲染。
"""

from __future__ import annotations

import os
from typing import Any

from deeparche.core.command_grammar import CommandResult
from deeparche.core.compaction import (
    COMPACT_SKIP_TEXT,
    SCHEMA_STATUS_EXACT,
    SCHEMA_STATUS_SOFT_FALLBACK,
)
from deeparche.orch.scope import SessionScope
from deeparche.product.orch.actions.base import (
    L_DIM,
    L_ERR,
    L_INFO,
    L_OK,
    L_WARN,
    CommandContext,
    _rebind_resume_approval,
    current_events,
    rebind_hot_reload,
    rebind_loop_components,
    require_writer_owner,
    save_session,
)
from deeparche.product.orch.actions.helpers import (
    emit_session_ref_error,
    emit_session_scan_diagnostics,
    fmt_session_time,
)
from deeparche.product.orch.command_args import AUTH_SUBCOMMANDS, SESSION_VIEWS
from deeparche.product.orch.session_service import (
    SESSION_LIST_DEFAULT_LIMIT,
    SessionService,
    find_session_meta as _find_session_meta,
    session_kind as _session_kind,
    view_match as _view_match,
)

_SESSIONS_USAGE = (
    "用法：/sessions list [main|subagent|all] [--limit N] [--cursor C] "
    "[--tree|--flat] [--ids] | resume <main|subagent|all> [<完整id>] "
    "[--detach|--promote] | "
    "show <完整id> [--limit N] | rename <完整id> <名称> | "
    "tag <完整id> <main|subagent> | "
    "copy [<完整id>] --to <工作区> [--move] | delete <完整id> | "
    "fork [event <user_event_id>] | "
    "revert status | undo [n|all] | "
    "revert <context|both|files> event <user_event_id> | turn <n> | "
    "checkpoint <label>")


#: 身份转换共享 helper（/sessions tag 与 resume --promote/--detach 共用单源）。
_LEGACY_IDENTITY_FIELDS = ("parent", "root", "lineage")


def _clean_identity_fields(checkpoint: dict) -> dict:
    """移除 legacy parent/root/lineage 字段（不修改 checkpoint 其他字段）。"""
    out = dict(checkpoint or {})
    for key in _LEGACY_IDENTITY_FIELDS:
        out.pop(key, None)
    return out


def _identity_tagged_checkpoint(checkpoint: dict, kind: str) -> dict:
    """按身份标签转换 checkpoint（main→primary / subagent→subagent + 清 legacy）。"""
    if kind not in ("main", "subagent"):
        raise ValueError(f"身份标签只允许 main|subagent: {kind!r}")
    out = _clean_identity_fields(checkpoint)
    out["agent_type"] = "primary" if kind == "main" else "subagent"
    return out
# event = user turn start；turn = 用户轮次；checkpoint = 保存点（与 user
# turn 标记独立）。
_RESUME_USAGE = (
    "用法：/sessions resume <main|subagent|all> [id] [--detach|--promote]"
    "（第一位置必须是视图；无默认 main）")
_SHOW_DEFAULT_LIMIT = 20


def _limit_value(ctx: CommandContext, raw: str, *,
                 positive: bool = False) -> int | None:
    label = "正整数" if positive else "非负整数"
    try:
        value = int(str(raw or "").strip())
    except (TypeError, ValueError):
        ctx.emit(f"  --limit 需要{label}：{raw!r}", L_ERR)
        return None
    if value < 0 or (positive and value == 0):
        ctx.emit(f"  --limit 需要{label}：{raw!r}", L_ERR)
        return None
    return value


def cmd_save(ctx: CommandContext, arg: str) -> CommandResult:
    """/save —— 保存当前会话（统一落盘入口由服务单源委托）。"""
    SessionService(ctx.session_mgr, work_dir=ctx.work_dir).save(ctx)
    ctx.emit(f"  会话已保存: {ctx.current_session_id}", L_DIM)
    return CommandResult.ok_result()




def _sessions_list(ctx: CommandContext, *, ids_only: bool = False,
                   view: str = "main", tree: bool = False,
                   limit: int = SESSION_LIST_DEFAULT_LIMIT,
                   cursor: str | None = None) -> CommandResult:
    from deeparche.product.orch.actions.helpers import fmt_message_count
    try:
        page = SessionService(
            ctx.session_mgr, work_dir=ctx.work_dir).list(
                view=view, limit=limit, cursor=cursor,
                tree=tree, ids=ids_only)
    except ValueError as exc:
        ctx.emit(f"  {exc}", L_ERR)
        return CommandResult.user_error("invalid_argument", "")
    sessions = page.sessions
    if ids_only:
        for s in sessions:
            ctx.emit(s.session_id, L_INFO)
        emit_session_scan_diagnostics(
            ctx, legacy_ids=page.legacy_ids, errors=page.errors)
        if page.has_more:
            ctx.emit(
                f"  还有更多会话：下一页使用 --cursor {page.next_cursor}",
                L_DIM)
        return CommandResult.ok_result()
    if not sessions:
        if cursor is not None:
            ctx.emit("  没有更多会话（已到末页）", L_DIM)
        else:
            ctx.emit("  没有保存的会话" if not page.total_known else
                     f"  没有匹配的会话（视图 {view}）", L_DIM)
        emit_session_scan_diagnostics(
            ctx, legacy_ids=page.legacy_ids, errors=page.errors)
        return CommandResult.ok_result()
    emit_session_scan_diagnostics(
        ctx, legacy_ids=page.legacy_ids, errors=page.errors)
    for s in sessions:
        name_part = f" ({s.name})" if s.name else ""
        t = fmt_session_time(s.last_active)
        kind = _session_kind(s)
        prefix = ""
        if tree and kind == "subagent":
            prefix = "  " * int(getattr(s, "depth", 0) or 0)
        extra = ""
        if kind == "subagent":
            extra = (f" | subagent | parent: "
                     f"{getattr(s, 'parent_session_id', '') or '-'}"
                     f" | depth: {getattr(s, 'depth', 0) or 0}")
        fork_parent = str(getattr(s, "fork_parent_session_id", "") or "")
        if fork_parent:
            extra += (f" | fork | parent: {fork_parent}"
                      f" | from: seq {int(getattr(s, 'forked_at_seq', 0) or 0)}")
        ctx.emit(f"  {prefix}{s.session_id}{name_part} | {s.role}{extra} | "
                 f"{fmt_message_count(s)} msgs | {t}", L_DIM)
    if page.has_more:
        ctx.emit(
            f"  还有更多会话：下一页使用 --cursor {page.next_cursor}", L_DIM)
    return CommandResult.ok_result()


def _sessions_rename(ctx: CommandContext, rest: list[str]) -> CommandResult:
    if len(rest) < 2:
        ctx.emit("用法：/sessions rename <完整id> <名称>（名称含空格请加引号）",
                 L_ERR)
        return CommandResult.user_error("missing_value", "")
    name = " ".join(rest[1:]).strip()
    if not name:
        ctx.emit("用法：/sessions rename <完整id> <名称>", L_ERR)
        return CommandResult.user_error("missing_value", "")
    result = SessionService(
        ctx.session_mgr, work_dir=ctx.work_dir).rename(rest[0], name)
    if result.resolution.error:
        emit_session_ref_error(ctx, result.resolution, action="命名会话")
        return CommandResult.user_error(result.resolution.error, "")
    target = result.session_id
    if not result.renamed:
        ctx.emit(f"  命名失败（会话不存在或不可写）: {target}", L_ERR)
        return CommandResult.user_error("write_failed", "")
    tail = "" if target == ctx.current_session_id else f" （{target[:8]}）"
    ctx.emit(f"  会话已命名为: {name}{tail}", L_OK)
    return CommandResult.ok_result()


def _sessions_tag(ctx: CommandContext, rest: list[str]) -> CommandResult:
    """/sessions tag <完整id> <main|subagent> —— 非切换身份标签转换。

    - 不 switch/不 resume/不写名单/不改 events/成本/快照/名字/其他 roster；
    - 活跃/持 writer lease 拒绝；acquire writer lease 后读/更新 checkpoint；
      失败回滚旧 checkpoint（写失败 fail-visible）；
    - main → agent_type=primary；subagent → agent_type=subagent；两者均清理
      legacy parent/root/lineage；幂等（checkpoint 等价时不写盘）。
    """
    from deeparche.orch.session_lock import SessionBusy
    from deeparche.product.orch.session_store import session_active

    if len(rest) != 2:
        ctx.emit("用法：/sessions tag <完整id> <main|subagent>", L_ERR)
        return CommandResult.user_error("missing_value", "")
    ref, kind_raw = rest[0].strip(), rest[1].strip().lower()
    if kind_raw not in ("main", "subagent"):
        ctx.emit("  身份标签只允许 main|subagent："
                 f"{rest[1]!r}", L_ERR)
        return CommandResult.user_error("invalid_choice", "")
    if ctx.session_mgr is None:
        ctx.emit("  会话存储不可用", L_ERR)
        return CommandResult.user_error("unavailable", "")
    service = SessionService(ctx.session_mgr, work_dir=ctx.work_dir)
    resolution = service.resolve(ref)
    if resolution.error:
        emit_session_ref_error(ctx, resolution, action="修改会话身份标签")
        return CommandResult.user_error(resolution.error, "")
    sid = resolution.session_id

    # 活跃/持写租约拒绝（不写任何状态）
    active = False
    try:
        active = bool(session_active(ctx.work_dir, sid))
    except Exception:                                      # noqa: BLE001
        active = False
    held = getattr(ctx.session_mgr, "writer_lease", None)
    lease_held = bool(held(sid) is not None) if callable(held) else False
    if active or lease_held:
        ctx.emit(f"  会话 {sid} 活跃或持写租约，拒绝身份标签修改"
                 f"（不切换/不写任何状态）", L_ERR)
        return CommandResult.user_error("session_busy", "")

    # 获取 writer lease（第二写者 busy/异常失败 fail-visible）
    acquire = getattr(ctx.session_mgr, "acquire_writer", None)
    if not callable(acquire):
        ctx.emit("  会话存储不支持写租约申请（无法安全写入 checkpoint）",
                 L_ERR)
        return CommandResult.user_error("unavailable", "")
    try:
        owner = require_writer_owner(ctx)
    except RuntimeError as exc:
        ctx.emit(f"  {exc}", L_ERR)
        return CommandResult.internal_error("missing_writer_owner", str(exc))
    try:
        acquire(sid, owner)
    except SessionBusy as exc:
        ctx.emit(f"  {exc}", L_ERR)
        return CommandResult.user_error("session_busy", "")
    except Exception as exc:                               # noqa: BLE001
        ctx.emit(f"  获取写租约失败: {type(exc).__name__}: {exc}", L_ERR)
        return CommandResult.user_error("write_failed", "")
    release = getattr(ctx.session_mgr, "release_writer", None)

    def _release() -> None:
        if callable(release):
            try:
                release(sid, owner)
            except Exception as exc:                       # noqa: BLE001
                ctx.emit(f"  释放写租约失败: {type(exc).__name__}: {exc}",
                         L_WARN)

    loader = (getattr(ctx.session_mgr, "load_detail", None)
              or getattr(ctx.session_mgr, "load_window", None))
    if not callable(loader):
        ctx.emit("  会话存储不支持 checkpoint 读取（无法修改身份）", L_ERR)
        _release()
        return CommandResult.user_error("unavailable", "")
    try:
        loaded = loader(sid)
    except Exception as exc:                               # noqa: BLE001
        ctx.emit(f"  读取会话 {sid} 失败: {type(exc).__name__}: {exc}",
                 L_ERR)
        _release()
        return CommandResult.user_error("corrupt_session", "")
    if not loaded:
        ctx.emit(f"  会话 {sid} 不存在（或缺少会话数据）", L_ERR)
        _release()
        return CommandResult.user_error("not_found", "")
    old_checkpoint = dict(loaded.get("checkpoint") or {})
    try:
        new_checkpoint = _identity_tagged_checkpoint(old_checkpoint, kind_raw)
    except ValueError as exc:
        ctx.emit(f"  {exc}", L_ERR)
        _release()
        return CommandResult.user_error("invalid_choice", "")
    kind_shown = "primary" if kind_raw == "main" else "subagent"
    if new_checkpoint == old_checkpoint:
        _release()
        ctx.emit(f"  会话 {sid} 身份已是 {kind_raw}"
                 f"（agent_kind={kind_shown}；幂等，未修改）", L_DIM)
        return CommandResult.ok_result()
    updater = getattr(ctx.session_mgr, "update_checkpoint", None)
    if not callable(updater):
        ctx.emit("  会话存储不支持 update_checkpoint（无法修改身份）",
                 L_ERR)
        _release()
        return CommandResult.user_error("unavailable", "")

    def _rollback() -> None:
        try:
            updater(sid, old_checkpoint)
        except Exception as exc:                           # noqa: BLE001
            ctx.emit(f"  回滚会话 {sid} 旧 checkpoint 失败: "
                     f"{type(exc).__name__}: {exc}", L_WARN)

    try:
        updated = updater(sid, new_checkpoint)
    except Exception as exc:                               # noqa: BLE001
        _rollback()
        _release()
        ctx.emit(f"  会话 {sid} 身份写入失败（已尝试回滚旧 checkpoint）："
                 f"{type(exc).__name__}: {exc}", L_ERR)
        return CommandResult.user_error("write_failed", "")
    if updated is False:
        _rollback()
        _release()
        ctx.emit(f"  会话 {sid} 身份写入失败（已尝试回滚旧 checkpoint）",
                 L_ERR)
        return CommandResult.user_error("write_failed", "")
    _release()
    ctx.emit(f"  会话 {sid} 身份已标记为: {kind_raw}"
             f"（agent_kind={kind_shown}；非切换，未改名单/事件/成本/名字）",
             L_OK)
    return CommandResult.ok_result()


def cmd_sessions(ctx: CommandContext, arg: str) -> CommandResult:
    """/sessions [list|resume|show|rename|copy|delete|fork|revert] —— 唯一会话命名空间。"""
    from deeparche.core.command_grammar import has_unclosed_quote, tokenize
    raw = arg or ""
    tokens = tokenize(raw)
    if has_unclosed_quote(tokens):
        ctx.emit("引号未闭合——请补全引号后重试", L_ERR)
        return CommandResult.user_error("unexpected_argument", "")
    vals = [t.value for t in tokens]
    sub = vals[0].lower() if vals else ""
    rest = vals[1:]
    if sub in ("", "list"):
        return _sessions_list_cmd(ctx, rest)
    if sub == "resume":
        return _sessions_resume(ctx, rest)
    if sub == "show":
        return _sessions_show(ctx, rest)
    if sub == "rename":
        return _sessions_rename(ctx, rest)
    if sub == "tag":
        return _sessions_tag(ctx, rest)
    if sub == "fork":
        return cmd_sessions_fork(ctx, rest)
    if sub == "revert":
        from deeparche.product.orch.actions.revert import cmd_sessions_revert

        tail = raw[tokens[0].end:] if tokens else ""
        return cmd_sessions_revert(ctx, tail)
    tail = raw[tokens[0].end:].strip() if tokens else ""
    if sub == "copy":
        return _sessions_copy(ctx, tail)
    if sub == "delete":
        return _sessions_delete(ctx, tail)
    ctx.emit(_SESSIONS_USAGE, L_ERR)
    return CommandResult.user_error("unknown_subcommand", "")


def _sessions_list_cmd(ctx: CommandContext, rest: list[str]) -> CommandResult:
    view = "main"
    ids_only = False
    tree = False
    flat = False
    limit = SESSION_LIST_DEFAULT_LIMIT
    cursor: str | None = None
    positionals: list[str] = []
    i = 0
    while i < len(rest):
        tok = rest[i]
        if tok == "--ids":
            ids_only = True
            i += 1
        elif tok == "--tree":
            tree = True
            i += 1
        elif tok == "--flat":
            flat = True
            i += 1
        elif tok == "--limit":
            if i + 1 >= len(rest):
                ctx.emit("  --limit 缺少取值", L_ERR)
                return CommandResult.user_error("missing_value", "")
            value = _limit_value(ctx, rest[i + 1], positive=True)
            if value is None:
                return CommandResult.user_error("invalid_choice", "")
            limit = value
            i += 2
        elif tok == "--cursor":
            if i + 1 >= len(rest):
                ctx.emit("  --cursor 缺少取值", L_ERR)
                return CommandResult.user_error("missing_value", "")
            cursor = rest[i + 1]
            i += 2
        elif tok.startswith("-"):
            ctx.emit(f"  未知选项：{tok}", L_ERR)
            return CommandResult.user_error("unexpected_argument", "")
        else:
            positionals.append(tok)
            i += 1
    if len(positionals) > 1:
        ctx.emit(_SESSIONS_USAGE, L_ERR)
        return CommandResult.user_error("unexpected_argument", "")
    if positionals:
        view = positionals[0].lower()
    if view not in SESSION_VIEWS:
        ctx.emit(_SESSIONS_USAGE, L_ERR)
        return CommandResult.user_error("invalid_choice", "")
    if tree and flat:
        ctx.emit("  --tree 与 --flat 互斥", L_ERR)
        return CommandResult.user_error("unexpected_argument", "")
    return _sessions_list(ctx, ids_only=ids_only, view=view,
                          tree=tree, limit=limit, cursor=cursor)


def _sessions_resume_parse(ctx: CommandContext,
                           rest: list[str]) -> tuple[str, str, bool, bool] | None:
    positionals: list[str] = []
    detach = False
    promote = False
    for tok in rest:
        if tok == "--detach":
            detach = True
        elif tok == "--promote":
            promote = True
        elif tok.startswith("-"):
            ctx.emit(f"  未知选项：{tok}", L_ERR)
            return None
        else:
            positionals.append(tok)
    if not positionals:
        ctx.emit(_RESUME_USAGE, L_ERR)
        return None
    if len(positionals) > 2:
        ctx.emit(_RESUME_USAGE, L_ERR)
        return None
    view = positionals[0].lower()
    if view not in SESSION_VIEWS:
        ctx.emit(_RESUME_USAGE, L_ERR)
        return None
    if detach and promote:
        ctx.emit("  --detach 与 --promote 互斥", L_ERR)
        return None
    return view, (positionals[1] if len(positionals) > 1 else ""), detach, promote


def _validate_view_target(ctx: CommandContext, view: str, sid: str,
                          sessions: list) -> bool:
    meta = _find_session_meta(sessions, sid)
    if meta is None:
        return True
    kind = _session_kind(meta)
    if view == "main" and kind != "primary":
        ctx.emit(f"  会话 {sid} 是 subagent 会话（视图 main 不匹配）", L_ERR)
        return False
    if view == "subagent" and kind != "subagent":
        ctx.emit(f"  会话 {sid} 是主会话（视图 subagent 不匹配）", L_ERR)
        return False
    return True


def _parent_active_error(ctx: CommandContext, sid: str, sessions: list, *,
                         detach: bool, promote: bool) -> str:
    if detach or promote:
        return ""
    meta = _find_session_meta(sessions, sid)
    if meta is None or _session_kind(meta) != "subagent":
        return ""
    parent = str(getattr(meta, "parent_session_id", "") or "")
    if not parent:
        return ""
    from deeparche.product.orch.session_store import session_active
    work_dir = getattr(ctx, "work_dir", "") or os.getcwd()
    if not session_active(work_dir, parent):
        return ""
    ctx.emit(f"  父会话 {parent} 仍在运行：子会话不能以根身份恢复。", L_ERR)
    ctx.emit("  如需显式脱离父子链："
             f"--exec \"/sessions resume subagent {sid} --detach\"", L_WARN)
    return "parent_active"


def _sessions_resume(ctx: CommandContext, rest: list[str]) -> CommandResult:
    parsed = _sessions_resume_parse(ctx, rest)
    if parsed is None:
        return CommandResult.user_error("missing_value", "")
    view, ref, detach, promote = parsed
    service = SessionService(
        ctx.session_mgr, work_dir=getattr(ctx, "work_dir", ""))
    scan = service.scan()
    sessions = list(scan.sessions)
    sid = ""
    if ref:
        resolution = service.resolve(ref, allow_missing=True)
        if resolution.error:
            emit_session_ref_error(ctx, resolution, action="恢复会话")
            return CommandResult.user_error(resolution.error, "")
        sid = resolution.session_id
        if not _validate_view_target(ctx, view, sid, sessions):
            return CommandResult.user_error("invalid_choice", "")
    else:
        emit_session_scan_diagnostics(
            ctx, legacy_ids=scan.legacy_ids, errors=scan.errors)
        candidates = [s for s in sessions if _view_match(view, s)]
        if not candidates:
            ctx.emit("  没有保存的会话" if not sessions else
                     f"  没有匹配的会话（视图 {view}）", L_DIM)
            return CommandResult.ok_result()
        from deeparche.product.orch.actions.helpers import (
            fmt_message_count as _fmt_count)
        candidates = sorted(
            candidates,
            key=lambda _s: _s.session_id == ctx.current_session_id)
        options = [
            (_s.session_id,
             f"{fmt_session_time(_s.last_active)}  "
             f"{(_s.name + '  ' + _s.session_id) if _s.name else _s.session_id}",
             f"{_fmt_count(_s)} msgs · {_s.role}"
             + (" · 当前" if _s.session_id == ctx.current_session_id
                else ""))
            for _s in candidates
        ]
        sid = ctx.select("选择要恢复的会话（输入过滤）", options)
        if sid is None:
            ctx.cancelled = True
            ctx.emit("  已取消", L_DIM)
            return CommandResult.ok_result()
        if not _validate_view_target(ctx, view, sid, sessions):
            return CommandResult.user_error("invalid_choice", "")
    error = _parent_active_error(ctx, sid, sessions,
                                 detach=detach, promote=promote)
    if error:
        return CommandResult.user_error(error, "")
    # RES-089：resume 是 writable 入口——必须在任何 load/update_checkpoint
    # 之前 acquire；第二进程 busy ⇒ fail-visible（不写任何状态）。
    from deeparche.orch.session_lock import SessionBusy
    lease = None
    acquired_here = False
    owner = ""
    acquire = getattr(ctx.session_mgr, "acquire_writer", None)
    if callable(acquire):
        try:
            owner = require_writer_owner(ctx)
        except RuntimeError as exc:
            ctx.emit(f"  {exc}", L_ERR)
            return CommandResult.internal_error(
                "missing_writer_owner", str(exc))
        held = getattr(ctx.session_mgr, "writer_lease", None)
        already = (held(sid) is not None) if callable(held) else False
        try:
            lease = acquire(sid, owner)
        except SessionBusy as exc:
            ctx.emit(f"  {exc}", L_ERR)
            return CommandResult.user_error("session_busy", "")
        acquired_here = not already

    def _release_new_lease() -> None:
        # 已切到目标会话（cmd_resume 中途失败）⇒ 保留租约更安全（不无锁写）。
        if (lease is not None and acquired_here
                and str(getattr(ctx, "current_session_id", "") or "") != sid):
            release = getattr(ctx.session_mgr, "release_writer", None)
            if callable(release):
                release(sid, owner)

    old_checkpoint: dict | None = None
    if detach or promote:
        loader = getattr(ctx.session_mgr, "load_window", None)
        if not callable(loader):
            ctx.emit("  会话存储不支持 load_window——无法修改身份/所有权", L_ERR)
            _release_new_lease()
            return CommandResult.user_error("unavailable", "")
        loaded = loader(sid)
        if not loaded:
            ctx.emit(f"  会话 {sid} 不存在（或缺少 events.jsonl）", L_ERR)
            _release_new_lease()
            return CommandResult.user_error("not_found", "")
        checkpoint = dict(loaded.get("checkpoint") or {})
        if checkpoint.get("agent_type") != "subagent":
            ctx.emit("  只有子代理会话支持 --detach/--promote", L_ERR)
            _release_new_lease()
            return CommandResult.user_error("invalid_choice", "")
        old_checkpoint = dict(checkpoint)
        if detach:
            checkpoint = _clean_identity_fields(checkpoint)
        if promote:
            # promote 是身份转换：结果必须是 primary 根——旧父子/根/祖先链
            # 不得残留（否则 agent_kind=primary 与 ownership 元数据矛盾）。
            checkpoint = _identity_tagged_checkpoint(checkpoint, "main")
        updater = getattr(ctx.session_mgr, "update_checkpoint", None)
        if not callable(updater):
            ctx.emit("  会话存储不支持 update_checkpoint——无法修改会话元数据",
                     L_ERR)
            _release_new_lease()
            return CommandResult.user_error("unavailable", "")
        try:
            updated = updater(sid, checkpoint)
        except Exception as exc:  # noqa: BLE001 —— 旧/损坏索引 fail-visible
            ctx.emit(f"  会话 {sid} 元数据不可写："
                     f"{type(exc).__name__}: {exc}", L_ERR)
            _release_new_lease()
            return CommandResult.user_error("write_failed", "")
        if updated is False:
            ctx.emit(f"  会话 {sid} 元数据写入失败", L_ERR)
            _release_new_lease()
            return CommandResult.user_error("write_failed", "")
    from deeparche.product.orch.actions.agent import cmd_resume
    result = cmd_resume(ctx, sid)
    if not result.ok:
        _release_new_lease()
        if old_checkpoint is not None:
            try:
                ctx.session_mgr.update_checkpoint(sid, old_checkpoint)
            except Exception as exc:  # noqa: BLE001
                ctx.emit(f"  回滚会话元数据失败：{type(exc).__name__}: {exc}",
                         L_WARN)
    return result


def _sessions_show(ctx: CommandContext, rest: list[str]) -> CommandResult:
    """`/sessions show <完整id> [--limit N]`——只读尾页（unit 数预算）。

    `--limit` 是本页 InteractionUnit 数（默认 20，范围 1..100）；
    单 unit 无论多大都完整返回，没有 8 MiB 字节页预算。
    """
    positionals: list[str] = []
    limit = _SHOW_DEFAULT_LIMIT
    i = 0
    while i < len(rest):
        tok = rest[i]
        if tok == "--limit":
            if i + 1 >= len(rest):
                ctx.emit("  --limit 缺少取值", L_ERR)
                return CommandResult.user_error("missing_value", "")
            value = _limit_value(ctx, rest[i + 1], positive=True)
            if value is None:
                return CommandResult.user_error("invalid_choice", "")
            limit = value
            i += 2
        elif tok.startswith("-"):
            ctx.emit(f"  未知选项：{tok}", L_ERR)
            return CommandResult.user_error("unexpected_argument", "")
        else:
            positionals.append(tok)
            i += 1
    if len(positionals) != 1:
        ctx.emit("用法：/sessions show <完整id> [--limit N]", L_ERR)
        return CommandResult.user_error("missing_value", "")
    try:
        view = SessionService(
            ctx.session_mgr, work_dir=ctx.work_dir).show(
                positionals[0], limit=limit)
    except ValueError as exc:
        ctx.emit(f"  {exc}", L_ERR)
        return CommandResult.user_error("invalid_argument", "")
    if view.resolution.error:
        emit_session_ref_error(ctx, view.resolution, action="查看会话")
        return CommandResult.user_error(view.resolution.error, "")
    if view.error == "unavailable":
        ctx.emit("  会话存储不支持轻量只读查询（只读查看）", L_ERR)
        return CommandResult.user_error("unavailable", "")
    if view.error == "migration_required":
        detail = str(getattr(view, "detail", "") or "")
        if detail:
            ctx.emit(f"  {detail}", L_ERR)
        else:
            emit_session_ref_error(
                ctx, view.resolution, action="查看会话")
        return CommandResult.user_error("migration_required", "")
    if view.error == "corrupt_session":
        ctx.emit(f"  会话 {view.session_id} 不可读：{view.detail}", L_ERR)
        return CommandResult.user_error("corrupt_session", "")
    if view.error == "not_found":
        ctx.emit(f"  会话 {view.session_id} 不存在（或缺少 events.jsonl）",
                 L_ERR)
        return CommandResult.user_error("not_found", "")
    sid = view.session_id
    meta = view.meta
    checkpoint = view.checkpoint
    # 头部消息数与 show footer/list 同一口径：load_window 的 meta.message_count
    # 已按对话 turn（与 turn_dicts 同源）给出（A1 2026-11-30）。
    kind = ("subagent" if checkpoint.get("agent_type") == "subagent"
            else "primary")
    name = str(getattr(meta, "name", "") or "")
    count = getattr(meta, "message_count", 0)
    estimate = bool(getattr(meta, "count_is_estimate", False))
    count_text = f"~{count}" if estimate and int(count or 0) >= 0 else str(count)
    ctx.emit(f"  会话: {sid} | 身份: {kind} | "
             f"智能体: {checkpoint.get('agent', '') or '-'} | "
             f"名称: {name or '（未命名）'} | 消息数: {count_text}", L_INFO)
    ctx.emit(f"  时间: {fmt_session_time(getattr(meta, 'last_active', 0) or 0)}"
             f" | parent: {checkpoint.get('parent', '') or '-'}"
             f" | root: {checkpoint.get('root', '') or '-'}"
             f" | depth: {getattr(meta, 'depth', 0) or 0}"
             f" | status: {checkpoint.get('status', '') or '-'}", L_DIM)
    _fork_parent = str(getattr(meta, "fork_parent_session_id", "") or "")
    if _fork_parent:
        _fork_from = str(getattr(meta, "forked_from_event_id", "") or "")
        ctx.emit(f"  fork: 来源 {_fork_parent}"
                 f" | root {getattr(meta, 'fork_root_session_id', '') or '-'}"
                 f" | from {_fork_from or '-'}"
                 f" @ seq {int(getattr(meta, 'forked_at_seq', 0) or 0)}", L_DIM)
    from deeparche.orch.transcript import turn_from_payload
    from deeparche.product.orch.transcript_view import display_record

    page = view.page
    dialogue: list[tuple[dict, Any]] = []
    for raw in getattr(page, "records", ()) or ():
        rec = display_record(raw)
        if not rec.get("visible"):
            continue
        if rec.get("role") == "control" or rec.get("kind") == "notice":
            continue
        turn = turn_from_payload(rec.get("payload") or {})
        if turn is not None:
            dialogue.append((rec, turn))
    if not dialogue:
        # A1 空态：会话可能只有命令/通知等控制记录——不能静默显示为空。
        ctx.emit("  （无对话 turn——该会话只有命令/通知等记录）", L_DIM)
        return CommandResult.ok_result()
    for rec, turn in dialogue:
        role = str(rec.get("role") or turn.role)
        content = str(turn.text or "")
        if role == "assistant" and turn.has_tool_calls:
            content = "tool_calls: " + ", ".join(
                part.tool_name or "?"
                for part in turn.parts if part.type == "tool_call")
        line = f"[{role}] {content[:300]}"
        ctx.emit(line, L_DIM)
    if getattr(page, "has_more", False):
        ctx.emit(f"…（只读显示最近一页（{limit} 个完整问答对 unit）；"
                 f"共 {count_text} 条——不改会话）", L_DIM)
    return CommandResult.ok_result()


def _sessions_copy(ctx: CommandContext, rest: str) -> CommandResult:
    """/sessions copy [<完整会话id>] --to <工作区> [--move]（定稿 4）。

    语义（精确）：**复制**会话到目标工作区（源 = 当前工作区；缺省复制**当前会话**）；
    **原会话保留**——移动需显式 `--move`（存储层校验全过后才删源）。
    源引用只接受完整 id：前缀即使唯一也列候选并要求重输。
    失败行为（可见）：目标未登记 / 已存在同名 / 会话缺失 ⇒ 拒绝并提示。
    """
    from deeparche.core.command_grammar import has_unclosed_quote, tokenize

    _tokens = tokenize(rest or "")
    if has_unclosed_quote(_tokens):
        ctx.emit("引号未闭合——请补全引号后重试", L_ERR)
        return CommandResult.user_error("unexpected_argument", "")
    parts = [token.value for token in _tokens]
    ref = ""
    target_ref = ""
    move = False
    i = 0
    while i < len(parts):
        tok = parts[i]
        if tok == "--to" and i + 1 < len(parts):
            target_ref = parts[i + 1]
            i += 2
        elif tok == "--move":
            move = True
            i += 1
        elif not ref:
            ref = tok
            i += 1
        else:
            ctx.emit(f"多余参数：{tok}（用法见 /help）", L_ERR)
            return CommandResult.user_error("unexpected_argument", "")
    if not target_ref:
        ctx.emit("用法：/sessions copy [<完整会话id>] --to <工作区> [--move]"
                 "（缺省复制当前会话；工作区名含空格加引号）", L_ERR)
        return CommandResult.user_error("missing_value", "")
    if ref.startswith("recent:"):
        ctx.emit("recent:N 批量选择已移除；请用完整会话 id"
                 "（/sessions list 查看 id）", L_ERR)
        return CommandResult.user_error("invalid_argument", "")

    copied = SessionService(
        ctx.session_mgr, work_dir=ctx.work_dir).copy(
            ref, target_ref, move=move,
            current_session_id=ctx.current_session_id)
    if copied.status == "target_invalid":
        ctx.emit(f"  {copied.detail}", L_ERR)
        return CommandResult.user_error("invalid_argument", "")
    if copied.status == "target_unregistered":
        ctx.emit(f"目标工作区未登记/无法解析：{target_ref}"
                 "——先 `/workspace add <路径>`（未信任目录不可写入）", L_ERR)
        return CommandResult.user_error("not_registered", "")
    if copied.status == "target_missing":
        ctx.emit(f"目标工作区目录缺失：{copied.target_path}", L_ERR)
        return CommandResult.user_error("not_found", "")
    if copied.status == "ref_error":
        emit_session_ref_error(ctx, copied.resolution, action="复制会话")
        return CommandResult.user_error(copied.resolution.error, "")
    if copied.status == "no_current":
        ctx.emit("当前无会话可复制——指定完整会话 id", L_ERR)
        return CommandResult.user_error("missing_value", "")
    sid = copied.session_id
    if copied.status == "ok":
        verb = "已移动" if copied.moved else "已复制"
        ctx.emit(f"{verb}会话 {sid} → {copied.target_display}"
                 f"（{copied.copied} 个文件，sha256 校验一致）", L_OK)
        if move:
            ctx.emit("  原会话已移除（--move 显式移动）；复制模式下原会话保留",
                     L_DIM)
        return CommandResult.ok_result()
    if copied.status == "exists":
        ctx.emit(f"拒绝复制 {sid}：目标已存在同名会话（不覆盖）", L_ERR)
    elif copied.status == "missing":
        ctx.emit(f"拒绝复制 {sid}：会话不存在（`/sessions` 查看 id）", L_ERR)
    else:
        ctx.emit(f"复制 {sid} 失败：{copied.reason}（源已保留——未丢数据）",
                 L_ERR)
    return CommandResult.user_error("copy_failed", "")



def _sessions_delete(ctx: CommandContext, rest: str) -> CommandResult:
    """/sessions delete <完整会话id> —— 删除会话及其**全部产物**（2026-10-13）。

    语义（精确）：
    - **产物全清**：平台自有格式（manifest/段/WAL）由存储自管；已登记的会话旁路
      产物（工具状态 `<sid>/.state/` 等）经**名册**清理——两者合起来才是"删干净"
      （此前 `delete` 只删 manifest + 段：WAL 与 `.state/` 成孤儿）。
    - **拒绝删除当前会话**：它仍在内存里，下一轮 finalize 会把它重新落盘 ⇒
      "删了又回来"是假删除。请先 `/new` 或 `/sessions fork` 切换（可见提示，不静默跳过）。
    - **只接受完整 id**：前缀即使唯一也列候选并拒绝；`recent:N` 批量删除已移除。
    - **破坏性 ⇒ 显式确认**（非交互环境默认拒绝——与 `/new` 同纪律）。
    """
    ref = (rest or "").strip()
    if not ref:
        ctx.emit("用法：/sessions delete <完整会话id>"
                 "（删除会话及其全部产物；当前会话需先 /new 或 /sessions fork）", L_ERR)
        return CommandResult.user_error("missing_value", "")
    if ctx.session_mgr is None:
        ctx.emit("  会话存储不可用", L_ERR)
        return CommandResult.user_error("unavailable", "")
    if ref.startswith("recent:"):
        ctx.emit("recent:N 批量删除已移除；请用完整会话 id"
                 "（/sessions list 查看 id）", L_ERR)
        return CommandResult.user_error("invalid_argument", "")

    service = SessionService(ctx.session_mgr, work_dir=ctx.work_dir)
    resolution = service.resolve(ref)
    if resolution.error:
        emit_session_ref_error(ctx, resolution, action="删除会话")
        return CommandResult.user_error(resolution.error, "")
    sid = resolution.session_id

    cur = ctx.current_session_id
    if sid == cur:
        ctx.emit(f"  拒绝删除当前会话 {cur} （仍在内存中——下一轮会重新落盘）；"
                 f"先 `/new` 或 `/sessions fork` 切换后再删", L_ERR)
        return CommandResult.user_error("current_session", "")
    if not ctx.confirm(f"删除会话 {sid} 及其全部产物（不可恢复）：{sid}，继续？"):
        ctx.emit("  已取消（会话保持）", L_DIM)
        return CommandResult.ok_result()

    # 单源（F5 2026-10-13）：`delete` 经 `session_entries` **一次**清掉该会话的
    # 全部产物（manifest/段/WAL + 名册家族）——不再另调 `drop_sidecars`
    # （双路径清同一批 + 后者恒 0 ⇒ "旁路产物 N 份"是死分支）。
    removed = service.delete(sid)
    if removed:
        ctx.emit(f"  已删除会话 {sid} （含全部产物）", L_OK)
        return CommandResult.ok_result()
    ctx.emit(f"  删除 {sid} 失败（会话不存在或不可写）", L_ERR)
    return CommandResult.user_error("delete_failed", "")


def cmd_cost(ctx: CommandContext, arg: str) -> CommandResult:
    """/cost —— 显示成本统计（2026-08-17：含上下文占用/估算对比/校验/明细）。"""
    # 上下文窗口（compaction.max_tokens——当前上下文占比显示用）
    window = None
    comp = getattr(ctx.components, "compaction", None)
    if comp is not None and getattr(comp, "max_tokens", 0):
        window = comp.max_tokens
    ctx.emit(ctx.cost_tracker.format_full(context_window=window), L_INFO)
    # 成本独立记账（DEC-000130）：父 /cost 仅父自身；child 成本从名单条目 id
    # + 子会话 cost_data 以独立 owner“子代理（独立记账）”分列，不并入父 total/
    # 父账本；缺失/legacy/multi-unit 标 partial/unknown；不读旧父事件摘要。
    try:
        from deeparche.product.orch.cost_view import roster_child_cost_rows
        mgr = getattr(ctx, "subagent_mgr", None)
        backend = (getattr(mgr, "_product_subagent_backend", None)
                   if mgr is not None else None)
        if backend is None and mgr is not None and callable(
                getattr(mgr, "roster_entries", None)):
            backend = mgr
        roster_entries = []
        if backend is not None:
            roster_entries = list(backend.roster_entries(
                str(getattr(ctx, "current_session_id", "") or "")) or [])
        rows = roster_child_cost_rows(
            getattr(ctx, "session_mgr", None), roster_entries)
        for _row in rows:
            _flags = []
            if _row["partial"]:
                _flags.append("partial")
            if _row["unknown"]:
                _flags.append("unknown")
            _suffix = f" [{'/'.join(_flags)}]" if _flags else ""
            _cost = _row["cost"]
            _cost_txt = (f"{_cost:.6f}"
                         if isinstance(_cost, (int, float))
                         and not isinstance(_cost, bool) else "—")
            _detail = (f" units={_row['unit_costs']}"
                       if _cost is None and _row.get("unit_costs") else "")
            _usage = _row.get("usage") or {}
            _label = (f"（{_row['label']}）"
                      if _row.get("label") else "")
            ctx.emit(
                f"  子代理（独立记账）: {_row['subagent_id']}{_label}"
                f" | 成本: {_cost_txt}{_detail}"
                f" | {_usage.get('input_tokens', 0)} in / "
                f"{_usage.get('output_tokens', 0)} out{_suffix}",
                L_DIM)
    except Exception:  # noqa: BLE001 —— 只读子成本展示失败不阻断 /cost
        pass
    return CommandResult.ok_result()


def cmd_max_turns(ctx: CommandContext, arg: str) -> CommandResult:
    """/max-turns <N> —— 设置最大轮次。"""
    parts = arg.split()
    if len(parts) == 1:
        try:
            n = int(parts[0])
            if n < 0:
                ctx.emit("  轮数必须 >= 0（0 = 不限制）", L_ERR)
                return CommandResult.user_error("invalid_value", "")
            ctx.loop.max_turns = n
            if ctx.runtime is not None:
                ctx.runtime.apply_overrides(max_turns=ctx.loop.max_turns)
            _suffix = "（不限制）" if n == 0 else ""
            ctx.emit(f"  max_turns: {ctx.loop.max_turns}{_suffix}", L_DIM)
        except ValueError:
            ctx.emit("  用法: /max-turns <数字>", L_ERR)
            return CommandResult.user_error("invalid_value", "")
    else:
        ctx.emit(f"  max_turns: {ctx.loop.max_turns}", L_DIM)
    return CommandResult.ok_result()


def cmd_verbose(ctx: CommandContext, arg: str) -> CommandResult:
    """/verbose [on|off|status] —— 明细显示开关（无参 = 切换）。

    2026-10-17（本地命令收编）：自 CLI REPL 本地分支**收进命令注册表**——
    它改的是**运行期可观测状态**（`runtime.apply_overrides(verbose=…)`）⇒
    属**命令语义**（不是纯 CLI 呈现）⇒ 走命令单源（`run_command`）⇒
    **自动进审计**（此前本地分支零记录）。
    """
    _v = arg.strip().lower()
    if _v == "status":
        ctx.emit(f"  verbose: {'on' if ctx.verbose else 'off'}", L_DIM)
        return CommandResult.ok_result()
    if _v in ("", "toggle"):
        ctx.verbose = not ctx.verbose
    elif _v in ("on", "off"):
        ctx.verbose = (_v == "on")
    else:
        ctx.emit("  用法: /verbose [on|off|status]（无参 = 切换）", L_ERR)
        return CommandResult.user_error("invalid_choice", "")
    if ctx.runtime is not None:
        ctx.runtime.apply_overrides(verbose=ctx.verbose)
    ctx.emit(f"  verbose: {'on' if ctx.verbose else 'off'}", L_DIM)
    return CommandResult.ok_result()


def cmd_cost_display(ctx: CommandContext, arg: str) -> CommandResult:
    """/cost-display [on|off|status] —— 成本显示开关（无参 = 切换）。

    2026-10-17（本地命令收编）：同 `cmd_verbose`——改运行期可观测状态 ⇒
    收进注册表 ⇒ 自动进审计。
    """
    _c = arg.strip().lower()
    if _c == "status":
        ctx.emit(f"  cost-display: {'on' if ctx.cost_display else 'off'}", L_DIM)
        return CommandResult.ok_result()
    if _c in ("", "toggle"):
        ctx.cost_display = not ctx.cost_display
    elif _c in ("on", "off"):
        ctx.cost_display = (_c == "on")
    else:
        ctx.emit("  用法: /cost-display [on|off|status]（无参 = 切换）", L_ERR)
        return CommandResult.user_error("invalid_choice", "")
    ctx.emit(f"  cost-display: {'on' if ctx.cost_display else 'off'}", L_DIM)
    return CommandResult.ok_result()


def cmd_name(ctx: CommandContext, arg: str) -> CommandResult:
    """/name <名称> —— 只给**当前会话**命名；指定会话改用 `/sessions rename`。"""
    from deeparche.core.command_grammar import has_unclosed_quote, tokenize
    tokens = tokenize(arg or "")
    if has_unclosed_quote(tokens):
        ctx.emit("引号未闭合——请补全引号后重试", L_ERR)
        return CommandResult.user_error("unexpected_argument", "")
    name = " ".join(t.value for t in tokens).strip()
    if not name:
        sessions = ctx.session_mgr.list_sessions()
        current = next((s for s in sessions
                        if s.session_id == ctx.current_session_id), None)
        if current and current.name:
            ctx.emit(f"  当前会话名称: {current.name}", L_DIM)
        else:
            ctx.emit("  当前会话未命名", L_DIM)
        ctx.emit("  用法: /name <名称>（指定会话用 /sessions rename）", L_DIM)
        return CommandResult.ok_result()
    save_session(ctx, name=name)
    ctx.emit(f"  会话已命名为: {name}", L_OK)
    return CommandResult.ok_result()




#: 压不动时的**事实陈述**（不是"你不需要压"的判断——2026-10-16 用户裁定）。
#: **文案单源在 core**（`core.compaction.COMPACT_SKIP_TEXT`——原因是内核的枚举，
#: 2026-10-18 自本文件下沉）；本层只加自己的语境前缀"未压缩："。


def _compact_hint(ctx: CommandContext) -> str:
    """压不动时的**可操作**提示（≠ 拒绝理由）——当前只有"窗口未配置"一种。

    ⚠ 读**真源**（`components.compaction.max_tokens`——装配期按**解析后**的
    `context_window` 写入），不读 `ctx.context_window` 副本：2026-10-16 实测该副本
    曾因"未随真源同步"而为 `None` ⇒ 本提示**误报**"未配置上下文窗口"，让用户以为
    配置没解析（实际解析正确）。**判据只许看真源**。
    """
    comp = getattr(ctx.components, "compaction", None)
    win = getattr(comp, "max_tokens", 0) if comp is not None else 0
    if not win or int(win) <= 0:
        return ("提示：未配置上下文窗口（`[models.<模型>] context_window`）——"
                "尾部预算不会按窗口收紧，自动压缩判定也会暂停")
    return ""


def _reset_compaction_attempt_state(compaction: Any) -> None:
    """清理**尝试级**摘要展示状态（PLAN-000479 D4）。

    每次压缩尝试开始/失败时调用：上一次成功的摘要正文/元信息不得在
    本次失败（结构拒绝/摘要失败/apply 失败）后继续残留，否则命令层会
    显示过期摘要或误报“压缩完成”。
    """
    compaction.last_summary = None
    compaction.last_compaction = {}


def cmd_compact(ctx: CommandContext, arg: str) -> CommandResult:
    """/compact —— **直接触发压缩**（用户显式要求）。

    自动/手动统一使用 `tail_turns` / `tail_tokens` / `pinned_user_policy`；
    本命令只跳过阈值与经济性判断（`force=True`），压缩边界不再隐式绕过配置。
    需要更激进压缩时请显式配置 `tail_turns=0`（仍保留当前在途回合 S）。

    压不动时**如实归因**（`no_turns` / `nothing_older` / `nothing_foldable`）——
    此前一律报"无需压缩（消息太少）"，既替用户下了"无需"的判断，又归因不准。

    状态真值（PLAN-000479 D4）：只有 `compact_now` 成功 + 结构判定通过 +
    `apply_compaction` 成功才显示“压缩完成”；尝试开始/失败清理
    `last_summary`/`last_compaction`，失败路径不写事件、不改上下文。
    """
    if hasattr(ctx.context, "turns") and ctx.components.compaction is not None:
        before = len(ctx.context.turns)
        # N6（2026-10-16 用户硬要求）：**压缩失败绝不损坏上下文**——压缩在
        # **临时变量**里完成，成功后才 append typed CompactionEvent；
        # 异常路径下 `context.turns` 与 `messages_log` **逐字节不变**。
        # （对照 kilo 曾发生的"压缩失败损坏上下文"事故；此前异常会直接
        #  冒泡到命令层——上下文虽未变，但失败**不可见**且命令中断。）
        # **直接触发**：只跳阈值/经济性；tail_turns/tail_tokens/pinned 配置仍生效
        _compaction = ctx.components.compaction
        # 尝试开始：清理上一次成功摘要（失败时不得残留/误报成功）。
        _reset_compaction_attempt_state(_compaction)
        try:
            result, reason = _compaction.compact_now(ctx.context.turns)
        except Exception as exc:                                  # noqa: BLE001
            _reset_compaction_attempt_state(_compaction)
            ctx.emit(f"  压缩失败（{type(exc).__name__}: {exc}）——"
                     "上下文未改动", L_ERR)
            return CommandResult.internal_error("compaction_failed", str(exc))
        if result is None:
            _reset_compaction_attempt_state(_compaction)
            ctx.emit("  未压缩：" + COMPACT_SKIP_TEXT.get(
                reason, reason or "原因未知"), L_DIM)
            _hint = _compact_hint(ctx)
            if _hint:
                ctx.emit(f"  {_hint}", L_DIM)
            return CommandResult.ok_result()
        _lc = getattr(_compaction, "last_compaction", None) or {}
        if not _lc.get("summary"):
            # compact_now 报成功但无摘要元信息：不得 apply 空信息后伪报成功。
            _reset_compaction_attempt_state(_compaction)
            ctx.emit("  压缩失败（摘要元信息缺失）——上下文未改动", L_ERR)
            return CommandResult.internal_error(
                "compaction_failed", "missing_compaction_meta")
        try:
            ctx.context.apply_compaction(_lc)
        except Exception as exc:                                  # noqa: BLE001
            # apply 失败：不落盘摘要标记、不改 messages_log；清理尝试级摘要。
            _reset_compaction_attempt_state(_compaction)
            ctx.emit(f"  压缩失败（{type(exc).__name__}: {exc}）——"
                     "上下文未改动", L_ERR)
            return CommandResult.internal_error("compaction_failed", str(exc))
        # PLAN-000466：apply 成功后旧 usage 不再是新窗口的压缩种子；
        # 失败路径不 reset（apply 抛错时不会走到这里）。
        _reset_compaction = getattr(
            ctx.components.compaction, "reset_after_compaction", None)
        if callable(_reset_compaction):
            _reset_compaction()
        # 摘要标记落盘（2026-09-14 修复：与自动压缩路径同源——此前
        # 手动压缩只 append CompactionEvent；messages_log 仅展示 marker（R5）
        # 丢失"摘要+回滚段"语义）
        from deeparche.product.orch.checkpoint import (
            append_compaction_summary,
        )
        _summary = _lc.get("summary")
        append_compaction_summary(ctx.messages_log, _lc)
        # B5 修复（2026-10-16 实测）：摘要标记此前只进了**内存** messages_log
        # ——本命令无 save_session ⇒ 重启后会话文件仍是压缩前（实测：命令报
        # "17 → 7 消息"，而落盘日志仍 17 条、压缩标记 0 个）⇒ 手动压缩白做。
        # 与 /sessions revert 同源（回滚路径本就 save_session）。
        save_session(ctx)
        after = len(result)
        # D7 摘要可见（2026-10-16）：此前只报条数——**摘要正文从不显示**，
        # 用户无从判断这次压缩保留了什么、是模型写的还是机械占位。
        _body = getattr(ctx.components.compaction, "last_summary", None)
        if _body:
            ctx.emit("  摘要正文:", L_DIM)
            for _line in str(_body).splitlines() or [""]:
                ctx.emit(f"    {_line}", L_INFO)
        _schema_status = str(_lc.get("schema_status") or "")
        if _schema_status == SCHEMA_STATUS_EXACT:
            ctx.emit("  摘要结构: exact（8 段完整）", L_DIM)
        elif _schema_status == SCHEMA_STATUS_SOFT_FALLBACK:
            ctx.emit("  摘要结构: soft_fallback（结构降级；原文保留，未补段）",
                     L_DIM)
        ctx.emit(f"  压缩完成: {before} → {after} 消息", L_OK)
        # 视图构成（**结构事实**——条数，无口径争议）。
        # ⚠ 本命令**不得**自算 token：上下文规模**只有一个口径**——真实 usage，
        # 由 `llm.pricing.CostTracker.format_summary` 在每轮成本行给出。
        # 此前这里用 `estimate_turn_tokens`（估算、且只算 turns 不含
        # system/tools/注入）自拼 `token ≈ 51 → 96` ⇒ 与成本行的
        # `ctx 12.9K/1.0M` 形成**两套口径、两套渲染实现**（2026-10-16 用户
        # 指正：根因是**展示层不统一 / 渲染分叉**，不是"压缩无收益"）。
        ctx.emit(f"  视图构成: 摘要 ×1 · 逐字保留 ×{_lc.get('tail_count', 0)}"
                 f" · 折叠 ×{_lc.get('folded', 0)}", L_DIM)
        # 规模**统一口径**（真实 usage——与成本行同源）：压缩后尚无真实值
        # ⇒ **不猜**，交由下一轮成本行给出。
        _api_in = getattr(ctx.components.compaction, "api_input", None)
        if _api_in:
            ctx.emit(f"  上下文规模: 上次请求输入 {_api_in} tok（真实）"
                     "——压缩后的真实规模见下一轮成本行", L_DIM)
        # D9（2026-10-16）：**压缩请求自身**的命中/成本归因——口径与成本行
        # **同源**（通道 C `cost_lines()` 来自供应商返回的真实 usage；不另造
        # 估算口径——见"渲染分叉"教训）。注入式下前缀命中 ⇒ 未命中极小。
        _svc = getattr(getattr(ctx.components, "summarizer", None),
                       "service", None)
        if _svc is not None:
            try:
                _line = (_svc.cost_lines() or {}).get("summarize") or {}
            except Exception:                                     # noqa: BLE001
                _line = {}
            _calls = int(_line.get("calls") or 0)
            if _calls:
                _tin = int(_line.get("input_tokens") or 0)
                _hit = int(_line.get("cache_read_tokens") or 0)
                _tout = int(_line.get("output_tokens") or 0)
                _rate = f"{_hit * 100 // _tin}%" if _tin else "N/A"
                _mode = ("注入式（复用会话前缀）"
                         if _lc.get("injected") else "隔离式（独立请求）")
                ctx.emit(f"  压缩请求: {_calls} 次 · {_mode} · 入 {_tin} tok"
                         f"（命中 {_hit}，{_rate}）· 出 {_tout} tok", L_DIM)
    else:
        ctx.emit("  压缩不可用（未装配压缩策略）", L_DIM)
    return CommandResult.ok_result()




def _auth_guide(ctx: CommandContext) -> CommandResult:
    """现有 /auth 无参指引（逐字保留）。"""
    ctx.emit("  API 密钥快速配置（1 分钟——两个保存位置任选）：", L_INFO)
    ctx.emit("    deeparche config auth --target local  # 项目本地级 ./.deeparche/（默认·安全）", L_DIM)
    ctx.emit("    deeparche config auth --target user   # 用户全局级 ~/.deeparche/（全局通用）", L_DIM)
    ctx.emit("  层级语义见 deeparche.example.toml 顶部注释。", L_DIM)
    return CommandResult.ok_result()


def _auth_help(ctx: CommandContext) -> CommandResult:
    ctx.emit("  /auth 子命令：", L_INFO)
    for _value, label, footer in AUTH_SUBCOMMANDS:
        ctx.emit(f"    /auth {label:<24} {footer}", L_DIM)
    ctx.emit("  真实密钥写入仍走：deeparche config auth（REPL 内不嵌套输入）。",
             L_DIM)
    return CommandResult.ok_result()


def _auth_status(ctx: CommandContext) -> CommandResult:
    """只读 provider/auth 状态；不回显密钥。"""
    from deeparche.orch.providers import api_key_env_name, resolve_api_key
    from deeparche.product.orch.config import resolve_config_source

    wd = str(getattr(ctx, "work_dir", "") or os.getcwd())
    try:
        src = resolve_config_source(wd)
        where = (f"{src.label} {src.dir}" if src.dir is not None
                 else "内置默认")
    except Exception as exc:  # noqa: BLE001 —— 只读状态诊断不阻断
        where = f"来源诊断失败（{type(exc).__name__}: {exc}）"
    active = str(getattr(ctx, "provider", "") or
                 getattr(getattr(ctx, "active_spec", None), "id", "") or "")
    model = str(getattr(ctx, "model", "") or "")
    ctx.emit(f"  配置来源: {where}", L_DIM)
    providers = getattr(ctx, "providers", {}) or {}
    if not isinstance(providers, dict) or not providers:
        ctx.emit("  未注册 provider（/auth 查看配置指引）", L_WARN)
    else:
        for pid in sorted(str(k) for k in providers):
            spec = providers.get(pid)
            raw = str(getattr(spec, "api_key", "") or "")
            if isinstance(spec, dict):
                raw = str(spec.get("api_key") or "")
            env_name = api_key_env_name(raw)
            if env_name:
                try:
                    configured = bool(resolve_api_key(spec))
                except Exception:  # noqa: BLE001
                    configured = False
                credential = (f"${{{env_name}}}（"
                              f"{'已配置' if configured else '未配置'}）")
            elif raw:
                credential = "<plaintext:redacted>"
            else:
                credential = "<missing>"
            mark = "  ← 当前" if pid == active else ""
            ctx.emit(f"  {pid:<20} {credential}{mark}", L_INFO)
    if active:
        ctx.emit(f"  当前: {active}/{model or '(未指定模型)'}", L_DIM)
    return CommandResult.ok_result()


def _auth_bootstrap_command(ctx: CommandContext, sub: str, provider: str) -> str:
    from deeparche.product.orch.config import resolve_config_source
    wd = str(getattr(ctx, "work_dir", "") or os.getcwd())
    layer = "local"
    try:
        src = resolve_config_source(wd)
        if src.layer in ("local", "user"):
            layer = src.layer
    except Exception:  # noqa: BLE001
        pass
    # 顺序保持 config auth --provider 连续（便于复制/测试）；target 放尾部。
    return (f"deeparche config auth --provider {provider} --{sub} "
            f"--target {layer}")


def cmd_auth(ctx: CommandContext, arg: str) -> CommandResult:
    """/auth [guide|status|reauth <id>|reconfigure <id>|help] —— 只读发现面。"""
    from deeparche.core.command_grammar import (
        has_unclosed_quote, quote_token, tokenize)
    _tokens = tokenize(arg or "")
    if has_unclosed_quote(_tokens):
        ctx.emit("引号未闭合——请补全引号后重试", L_ERR)
        return CommandResult.user_error("unexpected_argument", "")
    parts = [t.value for t in _tokens]
    sub = parts[0].lower() if parts else ""
    if not sub or sub == "guide":
        if len(parts) > 1:
            ctx.emit("用法：/auth [guide|status|help]（不接受尾随参数）", L_ERR)
            return CommandResult.user_error("unexpected_argument", "")
        return _auth_guide(ctx)
    if sub == "help":
        if len(parts) > 1:
            ctx.emit("用法：/auth help（不接受尾随参数）", L_ERR)
            return CommandResult.user_error("unexpected_argument", "")
        return _auth_help(ctx)
    if sub == "status":
        if len(parts) > 1:
            ctx.emit("用法：/auth status（不接受尾随参数）", L_ERR)
            return CommandResult.user_error("unexpected_argument", "")
        return _auth_status(ctx)
    if sub in ("reauth", "reconfigure"):
        if len(parts) < 2:
            ctx.emit(f"  用法: /auth {sub} <provider-id>（/auth help）", L_WARN)
            return CommandResult.user_error("missing_value", "")
        if len(parts) > 2:
            ctx.emit(f"  用法: /auth {sub} <provider-id>（provider 含空格请加引号）",
                     L_ERR)
            return CommandResult.user_error("unexpected_argument", "")
        ctx.emit("  " + _auth_bootstrap_command(ctx, sub, quote_token(parts[1])),
                 L_INFO)
        ctx.emit("  该命令在启动 bootstrap 中完成写入；REPL 内不嵌套输入。",
                 L_DIM)
        return CommandResult.ok_result()
    ctx.emit(f"  未知 /auth 子命令: {sub}（用 /auth help）", L_WARN)
    return CommandResult.user_error("unknown_subcommand", "")


def cmd_config(ctx: CommandContext, arg: str) -> CommandResult:
    """/config —— 显示当前配置；带管理子命令时转交统一配置管理器。

    2026-09-30（目标 ③ 切片 2，**加法式扩展**）：首词 ∈ get/set/unset/list/
    backups/restore → 委派 actions/config.run_config（改前备份 + 行级手术保注释
    + 回读校验）；**无参/其它 → 保持原"显示当前配置"行为不变**。
    2026-11-04 OUT-000115：`init` 已移出该命令面（bootstrap 走 `--init`）。

    2026-08-05（第二轮审计 P1-C）：全部改读 ctx 显式字段（此前 `args = ctx.args`
    漏收敛——TUI/示例形态缺字段崩溃 + runtime 依赖 None 崩溃）。

    """
    # 2026-10-20（真实 CLI 测试——判定收单）：本处原先自带一份首词白名单做
    # "要不要委派"的判定，而 `run_config` 按**剥离 `--file` 之后**的首词判定
    # ⇒ 两份判定必然漂移。实测 `/config --file permissions get approval.enabled`
    # 的首词是 `--file` ⇒ 不在白名单 ⇒ **静默落到"显示当前配置"**：用户以为
    # 查了键值，屏幕上却是配置摘要（退出码还是 0）。
    # 现只问 `run_config` 一句：它返回 None（没有管理子命令）才显示摘要——
    # 判定单点在 `actions/config.py::_SUBCOMMANDS`，本函数不再持有白名单。
    from deeparche.product.orch.actions.config import run_config
    handled = run_config(ctx, arg)
    if handled is not None:
        return handled
    from deeparche.product.orch.config import resolve_config_source
    ctx.emit("  当前配置：", L_DIM)
    # 2026-11-12（PROP-000038 / OUT-000229）：模型身份/声明模态/协议状态/
    # 参数由 ModelDescriptor 统一投影——/config 不再逐字段局部解析（思考
    # 档位不再猜 'low'；声明模态不因当前协议裁切）。
    from deeparche.orch.model_descriptor import build_model_descriptor
    from deeparche.product.orch.model_presentation import present_model
    _llm = getattr(getattr(ctx.components, "llm", None), "adapter", None)
    _model_name = (getattr(_llm, "model", "") or
                   getattr(ctx, "model", "") or "")
    _win = getattr(getattr(ctx.components, "compaction", None),
                   "max_tokens", 0)
    _desc = build_model_descriptor(
        getattr(ctx, "active_spec", None), _model_name,
        getattr(ctx, "toml_config", None),
        sampling=getattr(_llm, "sampling", None),
        thinking=getattr(ctx, "thinking", None),
        thinking_effort=getattr(ctx, "thinking_effort", None),
        max_output_tokens=getattr(ctx, "max_output_tokens", None),
        context_window=_win or None,
    )
    for _field in present_model(_desc, "detail"):
        ctx.emit(f"    {_field.label}: {_field.value}", L_INFO)
    ctx.emit(f"    max_turns:       {ctx.loop.max_turns}", L_INFO)
    # C3（2026-10-16）：与 banner 同一格式（`on`/`off`）——此前直印
    # Python bool（`True`/`False`），同屏两处风格不一。
    ctx.emit(f"    verbose:         {'on' if ctx.verbose else 'off'}", L_INFO)
    # P2 2026-10-30（pricing 展示单源）：显示当前模型**实际命中**的
    # ModelPricing，而不是 `[providers.<id>].pricing` 的原始 model→preset 映射。
    # 复用 orch.providers.resolve_pricing（与 /cost、/model 同一解析入口）；
    # 原始映射可作为辅助信息，但绝不能冒充当前模型的命中价。
    _model = getattr(getattr(getattr(ctx, "components", None), "llm", None),
                     "adapter", None)
    _model = getattr(_model, "model", "") or ""
    try:
        from deeparche.orch.providers import resolve_pricing
        _price, _price_src = resolve_pricing(
            getattr(ctx, "active_spec", None), _model,
            getattr(ctx, "cost_presets", {}) or {})
        if not getattr(_price, "priced", True):
            _price_text = f"unpriced（{_price_src}）"
        else:
            _price_text = f"{_price.fmt_prices()}（{_price_src}）"
    except Exception as exc:  # noqa: BLE001 —— 展示失败不阻断 /config
        _price_text = f"解析失败（{type(exc).__name__}: {exc}）"
    ctx.emit(f"    pricing:         {_price_text}", L_INFO)
    # A2③（2026-10-16）：压缩四项**读真源**（`components.compaction`——装配期
    # 按解析后的 `[compaction]` 建成的生效策略；与 `_compact_hint` / 上面的
    # `context_window`（C1）同一纪律：判据只许看真源）。ctx 上的四个同名字段
    # 是**装配前的副本**——仅在同值兜底：未装配压缩策略的构造面（第三方展示
    # 手工建 CommandContext / 既有用例）没有真源可读。
    _comp = getattr(ctx.components, "compaction", None)

    def _eff(name: str, fallback: Any) -> Any:
        _v = getattr(_comp, name, None)
        return fallback if _v is None else _v

    ctx.emit(f"    compact:         soft={_eff('soft_ratio', ctx.compact_soft)} "
             f"hard={_eff('hard_ratio', ctx.compact_hard)} "
             f"force={_eff('force_ratio', ctx.compact_force)} "
             f"tail={_eff('tail_tokens', ctx.compact_tail)}", L_INFO)
    ctx.emit(f"    history_max:     {ctx.history_max}", L_INFO)
    ctx.emit(f"    agent:           {ctx.start_preset.name} （{(ctx.start_preset.description or '')[:30]}）", L_INFO)
    if ctx.subagent_configs:
        ctx.emit(f"    subagents:       {', '.join(sorted(ctx.subagent_configs))}"
                 f"（并发≤{ctx.subagent_policy['max_concurrent'] or '∞'} "
                 f"总数≤{ctx.subagent_policy['max_total'] or '∞'}）", L_INFO)
    # P2 2026-09-16（X4 补齐）：基准 = 会话工作区（ctx.work_dir——装配传入；
    # CLI 上 ≡ os.getcwd()——直连回退仅旧调用方/fake ctx）；与 plan_writer
    # 同一纪律（路径基准单一）
    # 2026-10-03 两级来源：只展示**生效的那一层**（来源唯一——读写都指向它）
    _base = ctx.work_dir or os.getcwd()
    src = resolve_config_source(_base)
    ctx.emit(f"    配置来源:        {src.label} {src.dir}" if src.dir is not None
             else "    配置来源:        内置默认（两级均无配置文件）", L_DIM)
    # OUT-000309：组合模式/来源可见（effective 值按各自解析器展示）
    try:
        from deeparche.product.orch.config_compose import composition_summary
        _modes = composition_summary(getattr(ctx, "toml_config", None))
        if _modes:
            ctx.emit("    组合模式:", L_DIM)
            for _line in _modes:
                ctx.emit(f"      {_line}", L_DIM)
    except Exception as exc:  # noqa: BLE001 —— 诊断失败不阻断 /config
        ctx.emit(f"    组合模式:        诊断失败（{type(exc).__name__}: {exc}）",
                 L_WARN)
    return CommandResult.ok_result()


def cmd_checkpoint(ctx: CommandContext, arg: str) -> CommandResult:
    """/checkpoint [名称] —— 记录代码检查点（git 快照仓库）。"""
    if ctx.components.checkpoint is None:
        _reason = str(getattr(
            ctx.components, "snapshot_unavailable_reason", "") or "")
        if _reason:
            ctx.emit(f"  检查点不可用——{_reason}", L_WARN)
        else:
            ctx.emit("  检查点不可用（未检测到 git 或快照已禁用）", L_DIM)
        return CommandResult.user_error("unavailable", "")
    label = arg.strip() or f"checkpoint-{len(ctx.session.checkpoint.get('points', [])) + 1}"
    cp_hash = ctx.components.checkpoint.checkpoint(label)
    if cp_hash:
        # T4：检查点坐标 = 事件 `event_id`/`seq`（与回退/快照同一坐标）
        from deeparche.orch.transcript import DisplayProjector
        _events = list(current_events(ctx))
        _visible = [r for r in DisplayProjector.project(current_events(ctx))
                    if r.visible]
        _head = _visible[-1] if _visible else None
        _seq = int(_events[-1].seq) if _events else 0
        ctx.session.checkpoint.setdefault("points", []).append({
            "label": label, "hash": cp_hash, "seq": _seq,
            "event_id": _head.event_id if _head is not None else None,
        })
        # P1-6：检查点必须立即持久化（无 journal ⇒ save_session 明确失败，
        # 不再“显示成功但重启丢失”）。
        save_session(ctx)
        ctx.emit(f"  检查点已记录: {label} ({cp_hash[:8]})", L_OK)
        return CommandResult.ok_result()
    else:
        # A1（2026-10-16）**如实归因**：`_commit` 的三分契约是
        # ① 成功 ⇒ 非空 hash；② **无变更** ⇒ 同样返回当前 HEAD（**非空**，
        # 与成功同语义）；③ 真错误 ⇒ `raise RuntimeError`。
        # ⇒ 走到这里（**空串**）的唯一路径是 `rev-parse HEAD` 失败
        #   —— **快照仓库不可用（HEAD 不可读）**，与"无变更"无关。
        # 此前报"无变更？"把不可用说成了没有变更（用户会以为一切正常）。
        ctx.emit("  检查点创建失败：**快照仓库不可用**（HEAD 不可读）——"
                 "文件还原与 /diff 不可用；对话回退（/sessions revert）仍可用", L_DIM)
        return CommandResult.internal_error("checkpoint_failed", "")


def cmd_checkpoints(ctx: CommandContext, arg: str) -> CommandResult:
    """/checkpoints —— 列出全部检查点。"""
    if ctx.components.checkpoint is None:
        _reason = str(getattr(
            ctx.components, "snapshot_unavailable_reason", "") or "")
        if _reason:
            ctx.emit(f"  检查点不可用——{_reason}", L_WARN)
        else:
            ctx.emit("  检查点不可用（未检测到 git 或快照已禁用）", L_DIM)
        return CommandResult.user_error("unavailable", "")
    baseline = ctx.session.checkpoint.get("baseline", "")
    ctx.emit(f"  基线: {baseline[:8] if baseline else '无'}", L_DIM)
    points = ctx.session.checkpoint.get("points", [])
    if not points:
        ctx.emit("  无命名检查点（用 /checkpoint <label> 记录）", L_DIM)
    for point in points:
        ctx.emit(f"  {point.get('label', '?'):<20} {point['hash'][:8]}  "
                 f"事件 seq {point.get('seq', '?')}", L_INFO)
    ctx.emit("  回滚: /sessions revert status | undo [n|all] | "
             "<context|both|files> event <user_event_id> | turn <n> | "
             "checkpoint <label> | 记录: /checkpoint [label]"
             "（event/turn 回滚 user turn；checkpoint 是保存点）",
             L_DIM)
    return CommandResult.ok_result()


def cmd_sessions_fork(ctx: CommandContext, rest: list[str]) -> CommandResult:
    """`/sessions fork [event <user_event_id>]` —— 从当前时间线分叉新会话。

    语义在 `SessionBranchService`（唯一入口）：只复制对话前缀，不操作
    工作区文件；event 只接受 user turn start，目标 user event 不进入新分支。
    """
    from deeparche.product.orch.session_branch import (
        BranchForkNotSettled,
        BranchCheckpointNotCuttable,
        BranchSessionInactive,
        BranchTargetError,
        SessionBranchService,
    )

    event_id: str | None = None
    if rest:
        if len(rest) != 2 or rest[0].lower() != "event":
            ctx.emit("用法：/sessions fork [event <user_event_id>]"
                     "（event 仅接受 user turn start）", L_ERR)
            return CommandResult.user_error("unexpected_argument", "")
        event_id = rest[1]
    if getattr(ctx.context, "event_journal", None) is None:
        ctx.emit("  无法分叉：当前 Context 没有 EventJournal（事件真源）——"
                 "不复制当前窗口；请重新 /sessions resume main <id> 或 /new",
                 L_ERR)
        return CommandResult.user_error("unavailable", "")
    service = SessionBranchService(ctx)
    try:
        plan = (service.plan_fork_event(service.session_ref, event_id)
                if event_id else
                service.plan_fork_head(service.session_ref))
        try:
            result = service.commit_fork(plan)
        finally:
            # PLAN-000455 T3：commit 释放 fence；abort 幂等兜底异常窗口。
            service.abort_branch_plan(plan)
    except BranchTargetError as exc:
        ctx.emit(f"  无法分叉：{exc}", L_ERR)
        return CommandResult.user_error(exc.code, str(exc))
    except (BranchForkNotSettled, BranchCheckpointNotCuttable) as exc:
        ctx.emit(f"  无法分叉：{exc}", L_ERR)
        return CommandResult.user_error(exc.code, str(exc))
    except BranchSessionInactive as exc:
        ctx.emit(f"  无法分叉：{exc}", L_ERR)
        return CommandResult.user_error("unavailable", str(exc))
    except Exception as exc:                        # noqa: BLE001
        ctx.emit(f"  无法分叉：{exc}", L_ERR)
        return CommandResult.internal_error("fork_failed", str(exc))
    extra = (f"；工具状态已复制 {result.sidecars_copied} 份"
             if result.sidecars_copied else "")
    count = len(ctx.messages_log)
    if result.forked_from_event_id:
        detail = (f"事件前缀裁切至 seq {result.cursor}，"
                  f"保留 {count} 条消息")
    else:
        detail = f"完整复制 {count} 条消息"
    ctx._needs_post_cost = True
    ctx.emit(f"  已分叉新会话: {result.new_session_id}"
             f" （{detail}，原会话保留{extra}）",
             L_OK)
    return CommandResult.ok_result()


def cmd_new(ctx: CommandContext, arg: str) -> CommandResult:
    """/new —— 开始新对话（立即开始对话——原会话保留，上下文重置）。

    2026-08-17（用户需求）：与 /sessions fork 的区别——fork 继承历史分叉；/new
    清空上下文开始全新对话。实现要点（与 /sessions resume 同模式——重建 loop/
    context 后 REPL 经 _sync_repl_refs 每轮自动取最新引用）：
    - 原会话已随每轮 finalize 保存（无需显式保存）
    - 新会话：新 id + 空 messages_log + 空 checkpoint（baseline 继承——
      快照世界延续）
    - 上下文重建：system 保留（agent 预设人设不变——system 字节稳定），
      turns 清空、skills catalog 重放（persistent 注入——幂等）
    - cost_tracker 重置（pricing 继承）；loop 行为配置保留（copy_from）
    - 子代理 manager rebind 新 loop；计划模式状态重置
    """
    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.llm.pricing import CostTracker
    from deeparche.orch.session import new_session_id

    new_sid = new_session_id()
    old_sid = ctx.current_session_id
    # 会话切换需要活根运行实例 owner（旧释放/新 pending 后续第一轮同归属）；
    # 存储具备租约端口时缺失 owner fail-visible（不默认生成兜底）。
    _owner = ""
    _mgr = getattr(ctx, "session_mgr", None)
    _has_lease_port = (callable(getattr(_mgr, "acquire_writer", None))
                       or callable(getattr(_mgr, "release_writer", None)))
    if _has_lease_port:
        try:
            _owner = require_writer_owner(ctx)
        except RuntimeError as exc:
            ctx.emit(f"  {exc}", L_ERR)
            return CommandResult.internal_error(
                "missing_writer_owner", str(exc))

    # 2026-08-18（提醒审计）：/new 清空上下文是破坏性操作——有历史时
    # 显式确认（非交互环境安全默认拒绝——管道/脚本不误触；确认后原
    # 会话仍保留——/sessions resume 可回——提示已含）
    if ctx.messages_log and not ctx.confirm(
            f"开始新对话将清空当前上下文（{len(ctx.messages_log)} 条消息"
            f"——原会话 {old_sid} 保留可 /sessions resume main {old_sid} "
            f"恢复），继续？"):
        ctx.cancelled = True
        ctx.emit("  已取消（当前对话保持）", L_DIM)
        return CommandResult.ok_result()

    # 2026-12-05（OUT-000603）：/new 新建空会话必须携带当前 SystemPromptSpec——
    # 从当前 Context 取（Session 只读投影为后备），新 Context 与索引同源；
    # 否则空会话索引缺 system_spec，/sessions resume 会误判为 0.45.7 旧格式。
    old_spec = getattr(ctx.context, "spec", None)
    if old_spec is None:
        old_spec = getattr(ctx.session, "system_spec", None)
    system = getattr(ctx.session, "system_message", "") or ""
    if old_spec is not None and old_spec.render() != system:
        ctx.emit(
            "  /new 已停止：SystemPromptSpec.render() 与 session.system_message "
            "不一致（拒绝改写 system 字节或写入不一致索引）", L_ERR)
        return CommandResult.internal_error(
            "system_spec_mismatch",
            "SystemPromptSpec.render() != session.system_message")

    # 完整工具装配（DEC-000085 R5）：/new 不是热重载；always-on 热重载
    # 也不替代此处——按当前 active preset 的最新 agent.toml 完整重载 agent 工具。
    # 只重建工具面；system/identity 保持当前 session 快照（不在此处迁移）。
    _active_tools = ctx.tools
    _active_preset = getattr(ctx, "start_preset", None)
    if _active_preset is not None and getattr(ctx, "master_tools", None) is not None:
        try:
            from pathlib import Path
            from deeparche.product.orch.agents import (
                activate_agent_capabilities,
                load_preset,
            )

            _fresh = _active_preset
            _path = getattr(_active_preset, "path", None)
            if _path is not None and Path(str(_path)).is_dir():
                _loaded = load_preset(Path(str(_path)))
                if _loaded is not None:
                    _fresh = _loaded
            _active_tools = activate_agent_capabilities(
                ctx.loop, ctx.components, _fresh, ctx.master_tools,
                work_dir=ctx.work_dir,
                tools_config=(ctx.toml_config or {}).get("tools"),
                force=True)
            ctx.tools = _active_tools
            ctx.start_preset = _fresh
            if getattr(ctx, "loop", None) is not None:
                ctx.loop.tools = _active_tools
        except Exception as exc:                                  # noqa: BLE001
            ctx.emit(f"  新会话工具装配失败（保留当前工具面）: {exc}", L_WARN)
            _active_tools = ctx.tools
    # 新上下文：system 保留（session 记录的当前 system——含智能体人设）；
    # spec 与 system 同源（上面已取得并校验，system 字节不在此重写）。
    new_context = ContextManager(
        system_message=system,
        spec=old_spec,
        cleanup=getattr(ctx.context, "cleanup_settings", None))
    # 2026-12-05（统一延迟会话物化）：/new 只切换到内存 pending 会话——
    # 不创建 events.jsonl / session.json / lock；首次非生命周期命令由产品
    # 命令分发层 materialize，首次对话由 run_turn 的通用 ensure 落盘。
    _old_journal = (getattr(ctx.context, "event_journal", None)
                    if ctx.context is not None else None)
    # 2026-08-24（工具化——注入移除）：Skill 目录不再重放注入——技能
    # 可见性 = skill 工具族（tools 参数常驻——重建 context 自动可用）
    # loop 行为配置保留（max_turns/doom/截断/wait_policy 等——copy_from 与
    # /sessions resume 同模式）
    new_loop = AgentLoop.copy_from(ctx.loop, context=new_context,
                                   tools=ctx.tools)
    # 子代理 manager 动态读取当前上下文（components.loop 随后更新；无 rebind）
    # M1.2e：/new 的新 session + 新 root scope；approval owner 重建，
    # 不复用旧 scope 的 service。旧 service close 后旧 loop/context 置空。
    _new_scope = SessionScope(session_id=new_sid)
    if _owner:
        _new_scope.own("writer_owner", _owner)
    _rebind_resume_approval(
        old_loop=ctx.loop, old_context=ctx.context,
        context=new_context, loop=new_loop, scope=_new_scope,
        session_id=new_sid, work_dir=ctx.work_dir)
    ctx.scope = _new_scope
    # 会话态重置
    old_checkpoint = getattr(ctx.session, "checkpoint", {}) or {}
    ctx.loop = new_loop
    ctx.context = new_context
    # 0.43.1 P1-1：产品命令面显示/执行的 compaction 必须跟随新 loop；
    # 旧 components.compaction 不再持有旧 policy/context。
    rebind_loop_components(ctx.components, new_loop, new_context)
    # B4：hot reload 的 agent source/view 必须绑定新 loop；不能留旧句柄。
    # 0.50.0 Phase 3：绑定的是**当前 scoped registry**（激活后新对象）。
    _rebind_tools = getattr(
        getattr(ctx.components, "capability_set", None), "registry", None)
    if _rebind_tools is None:
        _rebind_tools = ctx.tools
    if hasattr(ctx, "master_tools"):
        ctx.master_tools = _rebind_tools
    rebind_hot_reload(ctx.hot_reload_ref, loop=new_loop,
                      components=ctx.components,
                      master_tools=_rebind_tools)
    ctx.messages_log = []
    ctx.current_session_id = new_sid
    ctx.pending_session = True
    ctx.session.checkpoint = {"baseline": old_checkpoint.get("baseline", "")}
    # 0.46：新会话注入当前工作区上下文快照（user 通道；不进 system）
    _ws = getattr(ctx.components, "workspace_context", None)
    if _ws is not None and hasattr(_ws, "inject_initial"):
        _ws.inject_initial(new_context, ctx.session.checkpoint)
    # 原地重置（2026-09-13 修复）：内核 usage_sink 闭包绑定 tracker 实例——
    # 替换实例会让新会话成本恒 0；restore_from({}) = 清空历史、保留实例与定价
    if ctx.cost_tracker is not None:
        ctx.cost_tracker.restore_from({})
    else:
        ctx.cost_tracker = CostTracker(pricing=None)
    # 旧会话日志收口（其内容已随上一轮 finalize 落盘；旧 pending 空会话
    # 无 journal、也不会因 /new 被落盘）

    if _old_journal is not None:
        try:
            _old_journal.close()
        except Exception:
            pass
    # RES-089：新会话租约由 ensure_session_journal 自动 acquire；旧会话
    # journal 已收口 ⇒ 释放旧 writable 租约。
    if old_sid and old_sid != new_sid:
        release_old = getattr(ctx.session_mgr, "release_writer", None)
        if callable(release_old):
            release_old(old_sid, _owner)
    ctx.emit(f"  已开始新对话: {new_sid} （原会话 {old_sid} 已收口——"
             f"如有内容已保存，/sessions resume main {old_sid} 可回）", L_OK)
    return CommandResult.ok_result()


def cmd_diff(ctx: CommandContext, arg: str) -> CommandResult:
    """/diff —— 会话以来变更的 diff 渲染（独立快照仓库——用户 git 零接触）。

    2026-08-16（快照仓库一致性修复——此前实现是混淆残留）：原实现直接
    `git diff`（cwd）——①要求用户项目是 git 仓库（违反 checkpoint.py
    明示的"用户项目无需 git"承诺）②展示的是用户自己的未提交变更
    （含与 agent 无关的修改）。现改用 SnapshotRepo：--git-dir 隔离
    仓库、基线 → 当前工作树——语义与 /sessions revert 同一快照世界。
    """
    try:
        # 用**会话的**快照仓库（与 baseline 哈希同仓库——ctx.components.
        # checkpoint；2026-08-16 修复：此前 SnapshotRepo(os.getcwd()) 新建
        # 仓库——与 baseline 分属不同仓库 → diff 永远空/污染错误仓库）。
        # 2026-10-15：**去掉兜底新建**——`components.checkpoint is None` 现在
        # 有明确含义（未装 git，或 `[snapshot].enabled = false` 整条能力停用）；
        # 此时新建仓库等于复活一个已关闭的能力、并再造出"第二个仓库实例"。
        repo = getattr(ctx.components, "checkpoint", None)
        if repo is None or not repo.available:
            ctx.emit("  快照能力不可用（未装 git，或 [snapshot].enabled = false）", L_ERR)
            return CommandResult.user_error("unavailable", "")
        baseline = ctx.session.checkpoint.get("baseline", "") or repo.current_hash()
        if not baseline:
            ctx.emit("  无基线快照（会话首轮后自动建立）", L_DIM)
            return CommandResult.ok_result()
        changed = repo.diff_files(baseline)
        # W-UI9（2026-09-29）：未跟踪**新文件**也算"会话以来变更"——
        # 与 /api/changes 两信封同义（此前新建文件在下次快照前不可见）
        names = changed + [p for p in repo.untracked_files() if p not in changed]
        if not names:
            ctx.emit("  会话以来无文件变更", L_DIM)
            return CommandResult.ok_result()
        ctx.emit(f"  变更 {len(names)} 个文件: {', '.join(names[:10])}", L_INFO)
        text = repo.diff_text(baseline, include_untracked=True)
        if len(text) > 3000:
            text = text[:3000] + "\n... [diff 已截断]"
        if text.strip():
            ctx.emit(text, L_INFO)
        return CommandResult.ok_result()
    except Exception as exc:
        ctx.emit(f"  diff 失败（{exc}）", L_ERR)
        return CommandResult.internal_error("diff_failed", str(exc))
