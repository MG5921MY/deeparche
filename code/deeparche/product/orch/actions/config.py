"""`/config` 管理子命令实现（2026-09-30 —— 目标 ③ 切片 2）。

统一配置管理器（`product/orch/config_manager.py`）的**唯一命令入口**：
CLI 交互 · `--exec "/config …"` · 服务面命令入口**同源**（无第二套实现）。

子命令（读写一体，全部**改前备份 + 回读校验**）：
- `list [<节>]`           列节内键（缺省列顶层节）
- `get <键路径>`          读值（键路径如 `display.verbose`）
- `set <键路径> <值>`     写值（值按 TOML 字面量解析：true/false/数字/字符串）
- `unset <键路径>`        删键（**只删该键行**，注释/同节它键保留）
- `backups [--ids] [--limit N] [--cursor C]`
                          列备份（稳定排序 (mtime,name) 倒序游标分页）
- `restore <备份文件名>`  从备份恢复（**恢复前也备份**）

目标文件（`--file`，缺省 `deeparche`）：
- `deeparche`    → 来源层 `<workspace>/deeparche.toml`
- `permissions`  → **同层** `<workspace>/permissions.toml`
（路径由既有 builder 提供——**路径单一**，命令层不拼路径。
`workspace` = 配置来源层：本地级 `./.deeparche/` 或用户级 `~/.deeparche/`。）

分层：命令层（`L_*` 文案 + 编排；不拼路径、不做 TOML 解析）；**示例资产目录
单源**在 `product/assets/example_assets.py`（本层只读它，不另立清单）。

T8 2026-10-06：`init` 的示例集与 `config_info` 说明书**同源**（同一份资产目录）
——"说明书不会指向 init 不认识的资产"（守卫机械断言）。

2026-11-04 OUT-000115：`/config init` 已删除；bootstrap 初始化改由
`deeparche config init` 调用本模块的 `init_config()`（资产复制逻辑仍为单源）。
"""

from __future__ import annotations

import os
import pathlib
import shutil
from pathlib import Path

from deeparche.core.command_grammar import CommandResult
from deeparche.product.orch.actions.base import (
    L_DIM,
    L_ERR,
    L_INFO,
    L_OK,
    L_WARN,
    CommandContext,
)
from deeparche.product.orch.config_write import ConfigWriteError

_USAGE = ("用法：/config list [节] ｜ show <键路径> ｜ set <键路径> <值> ｜ "
          "unset <键路径> ｜ backups [--ids] [--limit N] [--cursor C] ｜ "
          "restore <备份文件名> ［--file deeparche|permissions］")

#: 管理子命令集（**单源**）。2026-10-20 真实 CLI 测试：此前
#: `session.cmd_config` 另有一份**首词白名单**做"要不要委派"的判定，而本模块
#: 按"剥离 `--file` 后的首词"判定 ⇒ 两份判定必然漂移：
#:   - `/config --file permissions get approval.tool_confirmation` 首词是 `--file`
#:     ⇒ 不在白名单 ⇒ **静默落到"显示当前配置"**（用户以为查了值，实为摘要）；
#: 现判定收敛到本模块：CommandResult = 已按管理子命令处理（含可见报错）；
#: None = 没有管理子命令（调用方显示摘要）。调用方不再自带白名单。
#: 2026-11-04：`init` 已移出本命令面（bootstrap 走 `deeparche config init`）。
_SUBCOMMANDS: tuple[str, ...] = ("show", "set", "unset", "list",
                                 "backups", "restore")

# 文本类资产后缀（目录资产复制时按 UTF-8 + "\n" 归一；其余按字节原样复制
# ——不静默破坏二进制资产）
_TEXT_SUFFIXES = (".toml", ".py", ".md", ".txt", ".json", ".yaml", ".yml",
                  ".cfg", ".ini")


def _target(work_dir: str, which: str) -> str:
    """配置目标路径（既有 builder 单源——命令层不拼路径）。

    两者都落在**配置来源层的工作区**（读写同址）：来源唯一 ⇒ "设了生效"。
    """
    from deeparche.product.orch.config import (
        config_write_target,
        permission_write_target,
    )
    if which == "permissions":
        return str(permission_write_target(work_dir))
    if which != "deeparche":
        raise ValueError(f"未知配置类型 {which!r}（可选 deeparche|permissions）")
    return str(config_write_target(work_dir))


def init_config(target, *, emit=None,
                examples: tuple[str, ...] = ()) -> tuple[int, int]:
    """从**包内示例资产**生成缺失配置（**已存在不覆盖**）。

    `target` 必须是 `product.orch.config.BootstrapTarget`（由
    `resolve_bootstrap_target()` 唯一解析）；本函数不重新猜测层，避免
    "init 写 A、读取仍看 B"的第二条路径。

    Returns: `(created, kept)`。
    """
    from deeparche.product.orch.config import EXAMPLE_MAIN
    from deeparche.product.assets import example_assets as ea
    if emit is None:
        def emit(text: str, level: str = "info") -> None:
            print(text)
    try:
        wanted = _select_assets(examples)
    except Exception as exc:                 # noqa: BLE001 —— 资产选择失败须可见
        emit(f"配置目标解析失败：{exc}", L_ERR)
        return 0, 0
    created = kept = 0
    for a in wanted:
        dst = Path(target.directory) / Path(a.target)
        if dst.exists():
            emit(f"{a.label}：已存在，未改动 —— {dst}", L_WARN)
            kept += 1
            continue
        tpl = ea.locate(a)
        if tpl is None:
            # 兼容文案：主配置资产的资产名与历史字面量同源（EXAMPLE_MAIN）
            name = EXAMPLE_MAIN if a.key == "config" else a.pkg_rel
            emit(f"{a.label}：✗ 模板缺失（包内未找到 {name}）——未生成 {dst}",
                 L_ERR)
            continue
        # 换行显式 LF：与后续 `upsert_toml_keys` 的追加（"\n"）保持一致——
        # 否则同一文件里会混两种换行（模板在仓库里是 CRLF，检出后仍是）
        files = _copy_asset(tpl, dst)
        suffix = f"；{files} 个文件" if tpl.is_dir() else ""
        emit(f"{a.label}：已生成 —— {dst}（模板：{tpl}{suffix}）", L_OK)
        created += 1
    emit(f"init 完成：新增 {created} 个 · 保留 {kept} 个"
         f"（已存在一律不覆盖；配置层：{target.directory}）", L_INFO)
    return created, kept


def _select_assets(examples: tuple[str, ...]):
    """`--examples` → 资产清单（缺省 = 目录里标了 `default_init` 的资产）。

    类别取值 = `example_assets.kinds()` 或 `all`；未知类别 ⇒ ValueError
    （**fail-visible**——不静默少生成）。顺序恒为目录顺序（确定性）。
    """
    from deeparche.product.assets import example_assets as ea
    if not examples:
        return tuple(a for a in ea.assets() if a.default_init)
    picked: set[str] = set()
    for kind in examples:
        if kind == "all":
            return ea.assets()
        found = ea.assets_of_kind(kind)
        if not found:
            raise ValueError(f"未知示例类别 {kind!r}（可选："
                             f"{'/'.join(ea.kinds())}|all）")
        picked.update(a.key for a in found)
    return tuple(a for a in ea.assets() if a.key in picked)


def mode_for_generated(target: Path) -> int:
    """生成物新建 mode：deeparche 0600；其余（permissions/.env.example/普通）0644。"""
    if target.name == "deeparche.toml":
        return 0o600
    return 0o644


def _copy_asset(src: Path, dst: Path) -> int:
    """资产 → 落点（文件=单文件；目录=逐文件递归）——返回复制的文件数。

    文本按 UTF-8 + `"\\n"` 归一（与既有 toml 落盘一致——同一次 init 里不混
    两种换行）；非文本按字节原样复制。新建 mode 由 `mode_for_generated` 单源。
    """
    from deeparche.product.orch.config_write import atomic_write_text
    if src.is_dir():
        count = 0
        for item in sorted(src.rglob("*")):
            if item.is_dir() or "__pycache__" in item.parts:
                continue
            target = dst / item.relative_to(src)
            target.parent.mkdir(parents=True, exist_ok=True)
            if item.suffix.lower() in _TEXT_SUFFIXES:
                atomic_write_text(
                    target, item.read_text(encoding="utf-8"),
                    newline="\n", new_mode=mode_for_generated(target))
            else:
                shutil.copyfile(item, target)
                if os.name == "posix":
                    os.chmod(target, mode_for_generated(target))
            count += 1
        return count
    dst.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(dst, src.read_text(encoding="utf-8"), newline="\n",
                      new_mode=mode_for_generated(dst))
    return 1


def _literal(token: str):
    """TOML 字面量解析（标量 / 数组 / 内联表——单源 config_write）。"""
    from deeparche.product.orch.config_write import parse_toml_literal
    return parse_toml_literal(token)


def _catalog_lines(ctx: CommandContext) -> list[str]:
    """catalog 用户面（与 config_info/`/tools` 同一 PackageCatalog 数据源）。"""
    from deeparche.product.tools.namespace import package_catalog
    # 0.50.0 Phase 4（D26）：用户面 catalog 读当前 scoped registry。
    reg = getattr(ctx, "tools", None) or getattr(ctx, "master_tools", None)
    try:
        rows = package_catalog(reg).snapshot()
    except Exception as exc:  # noqa: BLE001
        return [f"包目录不可用（{type(exc).__name__}）：{exc}"]
    if not rows:
        return ["包目录：无记录（尚未注册任何包）"]
    out = [f"包目录（{len(rows)} 个）："]
    for row in rows:
        req = ",".join(row.get("config_requires") or ()) or "-"
        out.append(f"  {row.get('package_ref')}  [{row.get('status')}]  "
                   f"category={row.get('category')}  "
                   f"source={row.get('source')}  config_requires={req}")
    return out


def run_config(ctx: CommandContext, arg: str) -> CommandResult | None:
    """/config 的**管理子命令**实现（被 `session.cmd_config` 委派调用）。

    注意：注册命令是 `session.cmd_config`（无参 = 显示当前配置）——本函数
    不是注册入口，**不新增命令**（能力只增不减、命令数不变）。

    返回：
        CommandResult —— 已按管理子命令处理（正常执行，或已给出可见报错）；
        None —— 参数里没有管理子命令（`--file` 一类选项后面也没跟子命令，
                或整个参数为空）⇒ 调用方走"显示当前配置摘要"。

    "是不是管理子命令"的判定**只在本函数**（`_SUBCOMMANDS` 单源，且按**剥离
    `--file` 后**的首词判）——调用方不得再自带白名单（同一概念两套判定必漂移，
    见 `_SUBCOMMANDS` 的注释）。`init` 已移出本命令面（bootstrap 走
    `deeparche config init`），因此 `/config init` 会走未知子命令的可见报错。
    """
    from deeparche.core.command_grammar import has_unclosed_quote, tokenize
    from deeparche.product.orch.config_manager import ConfigManager
    work_dir = ctx.work_dir or os.getcwd()
    _tokens = tokenize(arg or "")
    if has_unclosed_quote(_tokens):
        ctx.emit("引号未闭合——请补全引号后重试", L_ERR)
        return CommandResult.user_error("unexpected_argument", "")
    tokens = [t.value for t in _tokens]
    which = "deeparche"
    if "--file" in tokens:
        i = tokens.index("--file")
        if i + 1 < len(tokens):
            which = tokens[i + 1]
        tokens = tokens[:i] + tokens[i + 2:]
    if not tokens:
        return None
    sub, rest = tokens[0], tokens[1:]
    if sub == "list" and rest and rest[0] == "packages":
        for line in _catalog_lines(ctx):
            ctx.emit(line, L_INFO if line.startswith("包目录") else L_DIM)
        return CommandResult.ok_result()
    if sub not in _SUBCOMMANDS:
        # 未知子命令**可见报错**（此前静默落到"显示摘要"——最坏形态：用户以为
        # 设置/查询生效了）。注意 `--file` 已在上方剥离，走到这里的首词就是
        # **用户真正想用的子命令**；`init` 不再属于本命令面。
        ctx.emit(f"未知子命令：{sub}——{_USAGE}", L_ERR)
        return CommandResult.user_error("unknown_subcommand", "")
    try:
        target = _target(work_dir, which)
    except Exception as exc:                 # noqa: BLE001 —— 路径解析失败须可见
        ctx.emit(f"配置目标解析失败：{exc}", L_ERR)
        return CommandResult.user_error("target_invalid", "")
    mgr = ConfigManager(
        target, kind=which,
        new_mode=0o600 if which == "deeparche" else 0o644)
    try:
        if sub == "list":
            if len(rest) > 1:
                ctx.emit("用法：/config list [section]（不接受尾随参数）", L_ERR)
                return CommandResult.user_error("unexpected_argument", "")
            section = rest[0] if rest else ""
            keys = mgr.keys(section)
            ctx.emit(f"{target} · [{section or '顶层'}] {len(keys)} 键", L_INFO)
            if section and not keys:
                ctx.emit("  （节不存在或为空——不会创建空段）", L_DIM)
            for k in keys:
                ctx.emit(f"  {k}", L_DIM)
            return CommandResult.ok_result()
        if sub == "show":
            if len(rest) != 1:
                ctx.emit(_USAGE, L_ERR)
                return CommandResult.user_error("missing_value", "")
            val = mgr.get(rest[0])
            ctx.emit(f"{rest[0]} = {val!r}" if val is not None
                     else f"{rest[0]} 未设置（文件：{target}）",
                     L_OK if val is not None else L_WARN)
            return CommandResult.ok_result()
        if sub == "set":
            if len(rest) < 2:
                ctx.emit(_USAGE, L_ERR)
                return CommandResult.user_error("missing_value", "")
            res = mgr.set(rest[0], _literal(" ".join(rest[1:])))
            if not res["verified"]:
                ctx.emit(f"⚠️ 已写入但回读不一致：{res['readback']!r}（{target}）", L_ERR)
                return CommandResult.user_error("readback_mismatch", "")
            if res.get("changed") is False:
                ctx.emit(f"{res['key']} = {res['value']!r}（值未变化，未写盘/无备份）",
                         L_DIM)
            else:
                ctx.emit(f"{res['key']} = {res['value']!r}（已落盘 + 回读一致）",
                         L_OK)
                ctx.emit(f"  备份：{res['backup'] or '（新文件，无需备份）'}",
                         L_DIM)
            ctx.emit("  想查该节/键的写法与可粘贴片段：调用 config_info"
                     "（只读说明书，不会改动配置）", L_DIM)
            return CommandResult.ok_result()
        if sub == "unset":
            if len(rest) != 1:
                ctx.emit(_USAGE, L_ERR)
                return CommandResult.user_error("missing_value", "")
            res = mgr.unset(rest[0])
            ctx.emit(("已删除 " if res["removed"] else "未找到 ") + str(rest[0]),
                     L_OK if res["removed"] else L_WARN)
            if res.get("backup"):
                ctx.emit(f"  备份：{res['backup']}", L_DIM)
            return CommandResult.ok_result()
        if sub == "backups":
            from deeparche.product.orch.config_manager import (
                CONFIG_BACKUPS_DEFAULT_LIMIT,
                backup_path,
            )
            ids_only = False
            limit = CONFIG_BACKUPS_DEFAULT_LIMIT
            cursor: str | None = None
            i = 0
            while i < len(rest):
                tok = rest[i]
                if tok == "--ids":
                    ids_only = True
                    i += 1
                elif tok == "--limit":
                    if i + 1 >= len(rest):
                        ctx.emit("  --limit 缺少取值", L_ERR)
                        return CommandResult.user_error("unexpected_argument", "")
                    raw = rest[i + 1]
                    try:
                        limit = int(str(raw).strip())
                    except (TypeError, ValueError):
                        ctx.emit(f"  --limit 需要正整数：{raw!r}", L_ERR)
                        return CommandResult.user_error("invalid_argument", "")
                    if limit < 1:
                        ctx.emit(f"  --limit 需要正整数：{raw!r}", L_ERR)
                        return CommandResult.user_error("invalid_argument", "")
                    i += 2
                elif tok == "--cursor":
                    if i + 1 >= len(rest):
                        ctx.emit("  --cursor 缺少取值", L_ERR)
                        return CommandResult.user_error("unexpected_argument", "")
                    cursor = rest[i + 1]
                    i += 2
                else:
                    ctx.emit("用法：/config backups [--ids] [--limit N] "
                             "[--cursor C]", L_ERR)
                    return CommandResult.user_error("unexpected_argument", "")
            try:
                page = mgr.backups(limit=limit, cursor=cursor)
            except ValueError as exc:
                ctx.emit(f"  {exc}", L_ERR)
                return CommandResult.user_error("invalid_argument", "")
            items = page.get("items") or []
            if ids_only:
                for item in items:
                    ctx.emit(str(item.get("name") or ""), L_INFO)
                if page.get("has_more"):
                    ctx.emit(
                        f"  还有更多备份：下一页使用 --cursor "
                        f"{page.get('next_cursor')}", L_DIM)
                return CommandResult.ok_result()
            d = backup_path(target, kind=which).parent
            if not items:
                if cursor is not None:
                    ctx.emit("  没有更多备份（已到末页）", L_DIM)
                else:
                    ctx.emit(f"备份目录：{d}（0 个）", L_INFO)
                return CommandResult.ok_result()
            ctx.emit(f"备份目录：{d}（本页 {len(items)} 个）", L_INFO)
            for item in items:
                ctx.emit(f"  {item.get('name')}", L_DIM)
            if page.get("has_more"):
                ctx.emit(
                    f"  还有更多备份：下一页使用 --cursor "
                    f"{page.get('next_cursor')}", L_DIM)
            return CommandResult.ok_result()
        if sub == "restore":
            if len(rest) != 1:
                ctx.emit(_USAGE, L_ERR)
                return CommandResult.user_error("missing_value", "")
            from deeparche.product.orch.config_manager import backup_path
            cand = pathlib.Path(backup_path(target, kind=which).parent) / rest[0]
            try:
                res = mgr.restore(cand)
            except FileNotFoundError:
                ctx.emit(f"备份不存在：{rest[0]}"
                         f"（用 /config backups 查看可用备份）", L_ERR)
                return CommandResult.user_error("missing_backup", rest[0])
            ctx.emit(f"已从备份恢复：{res['restored_from']}", L_OK)
            ctx.emit(f"  恢复前备份：{res['pre_backup'] or '（原文件不存在）'}", L_DIM)
            return CommandResult.ok_result()
    except (FileNotFoundError, ValueError, ConfigWriteError) as exc:
        # 用户输入/已知配置状态错误（备份不存在、越界路径、备份非法 TOML）：
        # user_error（exit2）——batch 继续；只有未预期内部异常才 fail-fast。
        ctx.emit(f"配置操作失败（{type(exc).__name__}）：{exc}", L_ERR)
        return CommandResult.user_error("config_failed", str(exc))
    except Exception as exc:                 # noqa: BLE001 —— 未预期异常须可见
        ctx.emit(f"配置操作失败（{type(exc).__name__}）：{exc}", L_ERR)
        return CommandResult.internal_error("config_failed", str(exc))
    return CommandResult.ok_result()
