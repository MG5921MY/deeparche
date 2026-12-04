"""工作区域命令——`/workspace`（2026-09-29 三端同源接线；2026-10-02 存储重设计）。

用户实测：**CLI 缺"把当前路径加入工作区（去重添加）"**——WebUI 侧栏能看到工作区，
CLI 却只能靠改注册文件。本命令是唯一入口：注册表一条 `CommandDef` →
CLI 交互 · CLI `--exec "/workspace add ."` 全部同源到达；与列表/信任判定
读同一份声明（`product/orch/workspaces.py`——**deeparche.toml `[workspace]`
键控条目**，2026-10-02 替换 workspaces.json 实验注册表：不迁移、不兼容）。

语义（定稿 1/4 + 2026-10-02 定案——**登记 = 信任 = 允许 harness 操作该目录树**）：
- `/workspace tree [n]`：**按工作区展示会话树**（每工作区列会话——现算
  `SessionMeta`，零机写状态）；n = 每区最多显示条数（缺省 5）
- `/workspace`（无参）/ `list`：列表——名称 · **别名** · 路径 · **信任=是** ·
  **是否当前** · 置顶 · 缺失（置顶为**手写声明**字段，非机写状态）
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


def _entries(work_dir: str):
    """登记条目单源（惰性导入——命令未用时零开销）。"""
    from deeparche.product.orch.workspaces import entries_for
    return entries_for(str(work_dir or os.getcwd()))


def _path_candidate(ref: str, work_dir: str) -> str:
    """把输入路径按 ctx.work_dir 锚定（绝对路径不组合）。"""
    from deeparche.product.orch.workspaces import normalize_path

    text = str(ref or "").strip()
    if text and not os.path.isabs(text):
        text = os.path.join(str(work_dir or os.getcwd()), text)
    return normalize_path(text or str(work_dir or os.getcwd()))


def _resolve(ref: str, work_dir: str):
    """统一解析入口（相对 work_dir > alias/name）——与 sessions copy 同源。"""
    from deeparche.product.orch.workspaces import resolve_workspace_ref
    return resolve_workspace_ref(ref, work_dir=work_dir)


def _current_entry(ctx: CommandContext):
    """当前 work_dir 的**精确**登记工作区（子目录不继承）。"""
    from deeparche.product.orch.workspaces import match_workspace
    return match_workspace(str(ctx.work_dir or os.getcwd()))


def _current_mark(entry, effective) -> str:
    """平铺列表里的当前标记（只有精确根可标记）。"""
    if effective is None:
        return ""
    from deeparche.product.orch.workspaces import normalize_path
    if os.path.normcase(normalize_path(entry.path)) != os.path.normcase(
            normalize_path(effective.path)):
        return ""
    return " ← 当前"


def _switch_work_dir(ctx: CommandContext, target: str) -> CommandResult:
    """切工作区（**与 `/cd` 共用同一实现**——`actions/cwd.py::switch_and_report`）。"""
    from deeparche.product.orch.actions.cwd import switch_and_report

    return switch_and_report(ctx, target)


def _tree(ctx: CommandContext, limit: int) -> CommandResult:
    """/workspace tree —— 按工作区展示会话树（现算 SessionMeta——零机写状态）。"""
    from deeparche.product.orch.paths import local_path
    from deeparche.product.orch.session_store import make_session_store

    rows = _entries(ctx.work_dir)
    if not rows:
        ctx.emit("（未登记工作区）——用 `/workspace add [路径]` 登记"
                 "（缺省 = 当前目录）", L_DIM)
        return CommandResult.ok_result()
    effective, _exact = _current_entry(ctx)
    # 置顶优先（手写声明字段），其余保持登记序
    rows = sorted(rows, key=lambda e: (not e.pinned, str(e.path)))
    for e in rows:
        mark = _current_mark(e, effective)
        pinned = " [置顶]" if e.pinned else ""
        alias = f"（{e.alias}）" if e.alias else ""
        if not os.path.isdir(e.path):
            ctx.emit(f"{e.display}{alias}  {e.path}{pinned}  [缺失]", L_DIM)
            continue
        ctx.emit(f"{e.display}{alias}  {e.path}{pinned}{mark}",
                 L_INFO if mark else L_DIM)
        try:
            sessions = make_session_store(local_path(e.path, "sessions")).list_sessions()
        except Exception:  # noqa: BLE001 —— 会话目录损坏不阻断其它工作区
            ctx.emit("    （会话目录不可读）", L_DIM)
            continue
        if not sessions:
            ctx.emit("    （无会话）", L_DIM)
            continue
        for s in sessions[: max(1, limit)]:
            from deeparche.product.orch.actions.helpers import (
                fmt_message_count, fmt_session_time)
            name = f"（{s.name}）" if s.name else ""
            ctx.emit(f"    {s.session_id}{name}  {fmt_session_time(s.last_active)}"
                     f"  {fmt_message_count(s)} 条", L_DIM)
        if len(sessions) > max(1, limit):
            ctx.emit(f"    … 还有 {len(sessions) - max(1, limit)} 个", L_DIM)
    return CommandResult.ok_result()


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
        if len(rest) > 1:
            ctx.emit("用法：/workspace tree [n]（只接受一个数量）", L_ERR)
            return CommandResult.user_error("unexpected_argument", "")
        try:
            limit = int(rest[0]) if rest else 5
        except ValueError:
            limit = 5
        return _tree(ctx, limit)

    if action in ("list", ""):
        if rest and rest != ["--ids"]:
            ctx.emit("用法：/workspace list [--ids]（不接受尾随参数）", L_ERR)
            return CommandResult.user_error("unexpected_argument", "")
        rows = _entries(ctx.work_dir)
        if "--ids" in rest:
            for e in rows:
                ctx.emit(e.path, L_INFO)
            return CommandResult.ok_result()
        if not rows:
            ctx.emit("（未登记工作区）——用 `/workspace add [路径]` 登记"
                     "（缺省 = 当前目录）", L_DIM)
            return CommandResult.ok_result()
        effective, _exact = _current_entry(ctx)
        ctx.emit(f"工作区 {len(rows)} 个（声明：deeparche.toml [workspace] "
                 "两级——本地 > 用户）", L_DIM)
        for e in rows:
            mark = _current_mark(e, effective)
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
        return CommandResult.ok_result()

    if action == "add":
        from deeparche.product.orch.workspaces import add_workspace, normalize_path
        target = rest_path or (ctx.work_dir or os.getcwd())
        path = _path_candidate(target, ctx.work_dir)
        if not os.path.isdir(path):
            ctx.emit(f"目录不存在：{path}", L_ERR)
            return CommandResult.user_error("not_found", "")
        known = _entries(ctx.work_dir)
        if any(normalize_path(e.path) == normalize_path(path) for e in known):
            ctx.emit(f"已登记（去重）：{path}", L_DIM)
            return CommandResult.ok_result()
        entry = add_workspace(path)
        ctx.emit(f"已登记工作区：{entry.path}", L_OK)
        return CommandResult.ok_result()

    if action == "remove":
        from deeparche.product.orch.workspaces import remove_workspace
        if not rest_path:
            ctx.emit("用法：/workspace remove <路径 | 名称 | 别名>", L_ERR)
            return CommandResult.user_error("missing_value", "")
        try:
            ws = _resolve(rest_path, ctx.work_dir)
        except ValueError as exc:
            ctx.emit(f"  {exc}", L_ERR)
            return CommandResult.user_error("invalid_argument", "")
        if ws is None:
            ctx.emit(f"未找到工作区：{rest_path}（用 `/workspace list` 查看名称/别名）",
                     L_ERR)
            return CommandResult.user_error("not_found", "")
        try:
            result = remove_workspace(ws.path)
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
        from deeparche.product.orch.config import resolve_work_dir
        if not rest:
            ctx.emit("用法：/workspace use <路径 | 名称 | 别名>", L_ERR)
            return CommandResult.user_error("missing_value", "")
        try:
            ws = _resolve(rest_path, ctx.work_dir)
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
        from deeparche.product.orch.workspaces import alias_key, set_alias
        if len(rest) < 2:
            ctx.emit('用法：/workspace rename <路径|名称|别名> <新别名>'
                     '（含空格用引号：/workspace rename x "我的 项目"；空别名 = 清除）',
                     L_ERR)
            return CommandResult.user_error("missing_value", "")
        if len(rest) > 2:
            ctx.emit("路径/别名含空格时必须加引号——本次未改动", L_ERR)
            return CommandResult.user_error("unexpected_argument", "")
        try:
            ws = _resolve(rest[0], ctx.work_dir)
        except ValueError as exc:
            ctx.emit(f"  {exc}", L_ERR)
            return CommandResult.user_error("invalid_argument", "")
        if ws is None:
            ctx.emit(f"未找到工作区：{rest[0]}（用 `/workspace list` 查看名称/别名）",
                     L_ERR)
            return CommandResult.user_error("not_found", "")
        alias = rest[1]
        key = alias_key(alias)
        if key:
            conflicts = [e.path for e in _entries(ctx.work_dir)
                         if e.alias and alias_key(e.alias) == key
                         and e.path != ws.path]
            if conflicts:
                ctx.emit(f"重名被拒：别名 {alias!r} 已被占用 —— "
                         f"{'; '.join(conflicts)}", L_ERR)
                return CommandResult.user_error("conflict", "")
        try:
            entry = set_alias(ws.path, alias, work_dir=ctx.work_dir)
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
