"""工作区域命令——`/workspace`（2026-09-29 三端同源接线；2026-10-02 存储重设计）。

2026-12-07 T1（PLAN-000406 §15.3）：业务抽到
`product/orch/workspace_service.py::WorkspaceService`——本 handler 只做
tokenize / grammar 错误 / 调服务 / 渲染；不再自行完成 add/remove/alias 业务。

用户实测：**CLI 缺"把当前路径加入工作区（去重添加）"**——WebUI 侧栏能看到工作区，
CLI 却只能靠改注册文件。本命令是唯一入口：注册表一条 `CommandDef` →
CLI 交互 · CLI `--exec "/workspace add ."` 全部同源到达；与列表/信任判定
读同一份声明（`product/orch/workspaces.py`——**deeparche.toml `[workspace]`
键控条目**，2026-10-02 替换 workspaces.json 实验注册表：不迁移、不兼容）。

语义（定稿 1/4 + 2026-10-02 定案——**登记 = 信任 = 允许 harness 操作该目录树**）：
- `/workspace tree [n] [--limit N] [--cursor C]`：按工作区**分页摘要**展示
  会话（工作区页默认 50/上限 500；每区仅取前 n 条会话，缺省 5——不再构造
  全工作区×会话树；需完整列表用 `/sessions list` 分页）
- `/workspace`（无参）/ `list [--ids] [--limit N] [--cursor C]`：分页列表——
  名称 · **别名** · 路径 · **信任=是** · **是否当前** · 置顶 · 缺失
  （置顶为**手写声明**字段，非机写状态）
- `add [路径]`：登记路径（缺省 = 当前工作目录 `ctx.work_dir`）——**去重**
  （realpath + Windows 大小写归一；已存在 → 不重复登记，可见提示）。
  写**用户级** deeparche.toml（config_write 单源——行级手术保注释）
- `remove <路径|名称|别名>`：摘除**用户级**声明（**不删会话文件**）；
  条目由本地层声明 ⇒ **可见拒绝**并指向声明文件（fail-visible）
- `use <路径|别名|名称>`：查登记 ⇒ **切工作区**（与 `/cd` **同一实现**——
  `actions/cwd.py::switch_and_report`；序列单源 `product/orch/reload.py`）；
  未登记 ⇒ 可见拒绝（不静默）
- `rename <路径|别名|名称> <别名>`：设别名（**唯一性校验**；大小写不敏感匹配；
  允许空格（引号））；重名 ⇒ **拒绝并列出冲突项**；空别名 = 清除

引用解析（与 `resolve_model_ref` 同构）：**路径精确 > 别名（casefold）>
名称（casefold）**；歧义 ⇒ 可见拒绝列候选。
"""

from __future__ import annotations

import os

from deeparche.product.orch.actions.base import (
    L_DIM,
    L_ERR,
    L_INFO,
    L_OK,
    CommandContext,
)
from deeparche.core.command_grammar import CommandResult, has_unclosed_quote, tokenize
from deeparche.product.orch.workspace_service import (
    WORKSPACE_LIST_DEFAULT_LIMIT,
    WorkspaceAliasConflict,
    WorkspacePathMissing,
    WorkspaceService,
)


def _switch_work_dir(ctx: CommandContext, target: str) -> CommandResult:
    """切工作区（**与 `/cd` 共用同一实现**——`actions/cwd.py::switch_and_report`）。"""
    from deeparche.product.orch.actions.cwd import switch_and_report

    return switch_and_report(ctx, target)


def _current_mark(service: WorkspaceService, entry) -> str:
    """平铺列表里的当前标记（只有精确根可标记——由服务信任状态派生）。"""
    return " ← 当前" if service.trust_status(entry.path).active else ""


def _positive_limit(ctx: CommandContext, raw: str) -> int | None:
    try:
        value = int(str(raw or "").strip())
    except (TypeError, ValueError):
        ctx.emit(f"  --limit 需要正整数：{raw!r}", L_ERR)
        return None
    if value < 1:
        ctx.emit(f"  --limit 需要正整数：{raw!r}", L_ERR)
        return None
    return value


def _tree(ctx: CommandContext, session_limit: int, *,
          limit: int = WORKSPACE_LIST_DEFAULT_LIMIT,
          cursor: str | None = None) -> CommandResult:
    """/workspace tree —— 工作区分页 + 每区会话摘要（不再构造全树）。"""
    from deeparche.product.orch.actions.helpers import (
        fmt_message_count, fmt_session_time)

    service = WorkspaceService(ctx.work_dir)
    try:
        page = service.list(limit=limit, cursor=cursor)
    except ValueError as exc:
        ctx.emit(f"  {exc}", L_ERR)
        return CommandResult.user_error("invalid_argument", "")
    if not page.entries:
        if cursor is not None:
            ctx.emit("（没有更多工作区）", L_DIM)
        else:
            ctx.emit("（未登记工作区）——用 `/workspace add [路径]` 登记"
                     "（缺省 = 当前目录）", L_DIM)
        return CommandResult.ok_result()
    size = max(1, session_limit)
    for e in page.entries:
        mark = _current_mark(service, e)
        pinned = " [置顶]" if e.pinned else ""
        alias = f"（{e.alias}）" if e.alias else ""
        if not os.path.isdir(e.path):
            ctx.emit(f"{e.display}{alias}  {e.path}{pinned}  [缺失]", L_DIM)
            continue
        ctx.emit(f"{e.display}{alias}  {e.path}{pinned}{mark}",
                 L_INFO if mark else L_DIM)
        try:
            sessions_page = service.sessions(e.path, view="all", limit=size)
        except Exception:  # noqa: BLE001 —— 会话目录损坏不阻断其它工作区
            ctx.emit("    （会话目录不可读）", L_DIM)
            continue
        if sessions_page.legacy_ids:
            ctx.emit(
                f"    （已跳过 {len(sessions_page.legacy_ids)} 个旧格式会话）",
                L_DIM)
        for err in tuple(str(item) for item in sessions_page.errors
                         if str(item or ""))[:3]:
            ctx.emit(f"    会话目录诊断: {err}", L_DIM)
        if not sessions_page.sessions:
            ctx.emit("    （无会话）", L_DIM)
            continue
        for s in sessions_page.sessions:
            name = f"（{s.name}）" if s.name else ""
            ctx.emit(f"    {s.session_id}{name}  {fmt_session_time(s.last_active)}"
                     f"  {fmt_message_count(s)} 条", L_DIM)
        if sessions_page.has_more:
            ctx.emit("    … 还有更多会话（用 /sessions list 分页查看）", L_DIM)
    if page.has_more:
        ctx.emit(
            f"  还有更多工作区：下一页使用 --cursor {page.next_cursor}", L_DIM)
    return CommandResult.ok_result()


def _parse_tree_args(ctx: CommandContext, rest: list[str]
                     ) -> tuple[int, int, str | None] | None:
    session_limit = 5
    limit = WORKSPACE_LIST_DEFAULT_LIMIT
    cursor: str | None = None
    positionals: list[str] = []
    i = 0
    while i < len(rest):
        tok = rest[i]
        if tok == "--limit":
            if i + 1 >= len(rest):
                ctx.emit("  --limit 缺少取值", L_ERR)
                return None
            value = _positive_limit(ctx, rest[i + 1])
            if value is None:
                return None
            limit = value
            i += 2
        elif tok == "--cursor":
            if i + 1 >= len(rest):
                ctx.emit("  --cursor 缺少取值", L_ERR)
                return None
            cursor = rest[i + 1]
            i += 2
        elif tok.startswith("-"):
            ctx.emit(f"  未知选项：{tok}", L_ERR)
            return None
        else:
            positionals.append(tok)
            i += 1
    if len(positionals) > 1:
        ctx.emit("用法：/workspace tree [n] [--limit N] [--cursor C]"
                 "（只接受一个数量）", L_ERR)
        return None
    if positionals:
        try:
            session_limit = int(positionals[0])
        except ValueError:
            session_limit = 5
    return session_limit, limit, cursor


def _parse_list_args(ctx: CommandContext, rest: list[str]
                     ) -> tuple[bool, int, str | None] | None:
    ids_only = False
    limit = WORKSPACE_LIST_DEFAULT_LIMIT
    cursor: str | None = None
    positionals: list[str] = []
    i = 0
    while i < len(rest):
        tok = rest[i]
        if tok == "--ids":
            ids_only = True
            i += 1
        elif tok == "--limit":
            if i + 1 >= len(rest):
                ctx.emit("  --limit 缺少取值", L_ERR)
                return None
            value = _positive_limit(ctx, rest[i + 1])
            if value is None:
                return None
            limit = value
            i += 2
        elif tok == "--cursor":
            if i + 1 >= len(rest):
                ctx.emit("  --cursor 缺少取值", L_ERR)
                return None
            cursor = rest[i + 1]
            i += 2
        elif tok.startswith("-"):
            ctx.emit(f"  未知选项：{tok}", L_ERR)
            return None
        else:
            positionals.append(tok)
            i += 1
    if positionals:
        ctx.emit("用法：/workspace list [--ids] [--limit N] [--cursor C]"
                 "（不接受尾随参数）", L_ERR)
        return None
    return ids_only, limit, cursor


def cmd_workspace(ctx: CommandContext, arg: str) -> CommandResult:
    """/workspace [tree|list|add|remove|use|rename] —— 工作区登记（去重）。"""
    _tokens = tokenize(arg or "")
    if has_unclosed_quote(_tokens):
        ctx.emit("引号未闭合——请补全引号后重试", L_ERR)
        return CommandResult.user_error("unexpected_argument", "")
    parts = [t.value for t in _tokens]
    action = (parts[0].lower() if parts else "list")
    rest = parts[1:] if len(parts) > 1 else []
    rest_path = " ".join(rest).strip()

    if action == "tree":
        parsed = _parse_tree_args(ctx, rest)
        if parsed is None:
            return CommandResult.user_error("unexpected_argument", "")
        session_limit, limit, cursor = parsed
        return _tree(ctx, session_limit, limit=limit, cursor=cursor)

    if action in ("list", ""):
        parsed = _parse_list_args(ctx, rest)
        if parsed is None:
            return CommandResult.user_error("unexpected_argument", "")
        ids_only, limit, cursor = parsed
        service = WorkspaceService(ctx.work_dir)
        try:
            page = service.list(limit=limit, cursor=cursor)
        except ValueError as exc:
            ctx.emit(f"  {exc}", L_ERR)
            return CommandResult.user_error("invalid_argument", "")
        rows = page.entries
        if ids_only:
            for e in rows:
                ctx.emit(e.path, L_INFO)
            if page.has_more:
                ctx.emit(
                    f"  还有更多工作区：下一页使用 --cursor "
                    f"{page.next_cursor}", L_DIM)
            return CommandResult.ok_result()
        if not rows:
            if cursor is not None:
                ctx.emit("（没有更多工作区）", L_DIM)
            else:
                ctx.emit("（未登记工作区）——用 `/workspace add [路径]` 登记"
                         "（缺省 = 当前目录）", L_DIM)
            return CommandResult.ok_result()
        ctx.emit(f"工作区 {len(rows)} 个（声明：deeparche.toml [workspace] "
                 "两级——本地 > 用户）", L_DIM)
        for e in rows:
            mark = _current_mark(service, e)
            flags = []
            if e.pinned:
                flags.append("置顶")
            if not os.path.isdir(e.path):
                flags.append("缺失")
            tag = f" [{'/'.join(flags)}]" if flags else ""
            alias_part = f" 别名={e.alias}" if e.alias else ""
            src = f"（{e.source}层声明）" if e.source and e.source != "user" else ""
            ctx.emit(f"  {e.display}{alias_part}  信任=是{tag}  {e.path}{src}{mark}",
                     L_INFO if mark else L_DIM)
        if page.has_more:
            ctx.emit(
                f"  还有更多工作区：下一页使用 --cursor {page.next_cursor}",
                L_DIM)
        return CommandResult.ok_result()

    if action == "add":
        service = WorkspaceService(ctx.work_dir)
        target = rest_path or (ctx.work_dir or os.getcwd())
        try:
            result = service.create(target)
        except WorkspacePathMissing as exc:
            ctx.emit(str(exc), L_ERR)
            return CommandResult.user_error("not_found", "")
        if not result.created:
            ctx.emit(f"已登记（去重）：{result.path}", L_DIM)
            return CommandResult.ok_result()
        ctx.emit(f"已登记工作区：{result.entry.path}", L_OK)
        return CommandResult.ok_result()

    if action == "remove":
        service = WorkspaceService(ctx.work_dir)
        if not rest_path:
            ctx.emit("用法：/workspace remove <路径 | 名称 | 别名>", L_ERR)
            return CommandResult.user_error("missing_value", "")
        try:
            ws = service.resolve(rest_path)
        except ValueError as exc:
            ctx.emit(f"  {exc}", L_ERR)
            return CommandResult.user_error("invalid_argument", "")
        if ws is None:
            ctx.emit(f"未找到工作区：{rest_path}（用 `/workspace list` 查看名称/别名）",
                     L_ERR)
            return CommandResult.user_error("not_found", "")
        try:
            result = service.delete(ws)
        except ValueError as exc:
            # 可见拒绝（条目由其它层声明——指向声明文件；不静默改他人文件）
            ctx.emit(f"  {exc}", L_ERR)
            return CommandResult.user_error("declared_elsewhere", "")
        layers = [str(x) for x in (result.get("still_declared") or []) if x]
        tail = ""
        if layers:
            tail = f"（注意：仍由 {','.join(layers)} 层声明——信任保留）"
        ctx.emit(f"已移除工作区：{result['path']}  **会话文件保留**{tail}", L_OK)
        return CommandResult.ok_result()

    if action == "use":
        service = WorkspaceService(ctx.work_dir)
        if not rest:
            ctx.emit("用法：/workspace use <路径 | 名称 | 别名>", L_ERR)
            return CommandResult.user_error("missing_value", "")
        try:
            ws = service.resolve(rest_path)
        except ValueError as exc:
            ctx.emit(f"  {exc}", L_ERR)
            return CommandResult.user_error("invalid_argument", "")
        if ws is None:
            ctx.emit(f"未登记/无法解析工作区：{rest_path}——先 `/workspace add <路径>`"
                     "（仅精确路径信任；子目录不继承）", L_ERR)
            return CommandResult.user_error("not_registered", "")
        path = str(ws.path)
        if not os.path.isdir(path):
            ctx.emit(f"工作区目录缺失：{path}（声明保留——可移动后重新 add）", L_ERR)
            return CommandResult.user_error("not_found", "")
        ctx.emit(f"目标工作区：{ws.display}"
                 f"{f'（{ws.alias}）' if ws.alias else ''}  {path}", L_DIM)
        return _switch_work_dir(ctx, path)

    if action == "rename":
        service = WorkspaceService(ctx.work_dir)
        if len(rest) < 2:
            ctx.emit('用法：/workspace rename <路径|名称|别名> <新别名>'
                     '（含空格用引号：/workspace rename x "我的 项目"；空别名 = 清除）',
                     L_ERR)
            return CommandResult.user_error("missing_value", "")
        if len(rest) > 2:
            ctx.emit("路径/别名含空格时必须加引号——本次未改动", L_ERR)
            return CommandResult.user_error("unexpected_argument", "")
        try:
            ws = service.resolve(rest[0])
        except ValueError as exc:
            ctx.emit(f"  {exc}", L_ERR)
            return CommandResult.user_error("invalid_argument", "")
        if ws is None:
            ctx.emit(f"未找到工作区：{rest[0]}（用 `/workspace list` 查看名称/别名）",
                     L_ERR)
            return CommandResult.user_error("not_found", "")
        alias = rest[1]
        try:
            service.update(ws, alias)
        except WorkspaceAliasConflict as exc:
            ctx.emit(f"重名被拒：别名 {exc.alias!r} 已被占用 —— "
                     f"{'; '.join(str(x) for x in exc.conflicts)}", L_ERR)
            return CommandResult.user_error("conflict", "")
        except ValueError as exc:
            ctx.emit(f"  {exc}", L_ERR)
            return CommandResult.user_error("invalid_argument", "")
        shown = alias if alias else "（已清除别名）"
        ctx.emit(f"已设别名：{ws.path} → {shown}", L_OK)
        return CommandResult.ok_result()

    ctx.emit(f"未知子命令 {action!r}——用法：/workspace "
             f"[tree [n] | list | add [路径] | remove <…> | use <…> "
             f"| rename <…> <别名>]", L_ERR)
    return CommandResult.user_error("unknown_subcommand", "")
