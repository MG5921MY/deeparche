"""目录域命令 —— `/pwd` 与 `/cd`（2026-10-01 命令面补全批次 · 第 2 步）。

语义（用户 2026-10-01 裁决：**workspace = "该目录允许被 harness 操作"**）：
- `/pwd`：显示**生效**工作目录 + 精确命中的工作区（名/别名）；子目录不继承；
- `/cd [路径]`：切换工作区（**运行时**生效，不是改显示）——
  * **未登记目录一律拒绝**（严格信任语义），并给出可执行的下一步（`/workspace add <路径>`）；
  * 归一化 / 信任门禁 / 幂等 / 结果契约走**单一入口**
    `product/orch/reload.py::reload_workspace`（**序列单源**——本模块不重复判门禁）；
  * 生效走运行时的 `reload_workspace`（**重装配 + 新会话**：重载配置/权限/指令/
    技能/MCP/沙箱/工具，并开新会话——原会话按 work_dir 保留，`/sessions resume` 可回）。
- **本面没有该能力时可见提示**——绝不静默 no-op ✗。

归属：目录/cwd 域命令（与 `workspace`（登记域）、`session`（会话域）并列，互不越界）。
"""

from __future__ import annotations

import os

from deeparche.core.command_grammar import CommandResult, path_rest
from deeparche.product.orch.actions.base import (
    L_DIM,
    L_ERR,
    L_INFO,
    L_OK,
    L_WARN,
    CommandContext,
)


def _display_name(entry) -> str:
    """工作区显示名（默认 = 文件夹名；可经 `/workspace rename` 设别名）。"""
    return entry.display


def cmd_pwd(ctx: CommandContext, arg: str) -> CommandResult:
    """/pwd —— 显示生效工作目录 + 命中的工作区（单源：work_dir + 用户级白名单）。"""
    from deeparche.product.orch.workspaces import match_workspace

    work_dir = str(ctx.work_dir or resolve_default())
    ctx.emit(f"工作目录：{work_dir}", L_INFO)
    entry, _exact = match_workspace(work_dir)
    if entry is None:
        ctx.emit("  未登记为工作区（仅精确路径信任；子目录不继承）——"
                 "用 `/workspace add`（缺省 = 当前目录）登记", L_WARN)
        return CommandResult.ok_result()
    ctx.emit(f"  工作区：{_display_name(entry)}", L_OK)
    return CommandResult.ok_result()


def resolve_default() -> str:
    """默认工作目录（**单一入口**——与 `--work-dir` 同源的默认分支）。"""
    from deeparche.product.orch.config import resolve_work_dir
    return resolve_work_dir(None)


def switch_and_report(ctx: CommandContext, target: str) -> CommandResult:
    """工作区切换 + 统一回执（`/cd` 与 `/workspace use` **同一实现**）。

    门禁 / 归一化 / 幂等 / 结果契约在 `product/orch/reload.py`（**序列单源**）——
    本函数只做"调钩子 + 展示"，**不重复判门禁**（消除"两处各判一次"的漂移）。
    """
    reload = getattr(ctx, "reload_workspace", None)
    if not callable(reload):
        # 本面未接线 ⇒ 可见失败（绝不假装已切换——那会让显示与工具实际 cwd 不一致）
        ctx.emit("本面暂不支持运行时切换目录——重启时用 `--work-dir <路径>` 指定",
                 L_ERR)
        return CommandResult.user_error("unsupported", "")
    result = reload(target) or {}
    if not result.get("ok"):
        # 失败原因与修复指引由序列单源给出（可直接展示的整段 hint）
        ctx.emit(str(result.get("hint") or f"切换失败：{target}"), L_ERR)
        return CommandResult.user_error("switch_failed", "")
    resolved = str(result.get("work_dir") or target)
    ctx.work_dir = resolved
    if result.get("noop"):
        ctx.emit(f"已在目标工作区：{resolved}", L_DIM)
        return CommandResult.ok_result()
    ctx.emit(f"已切换到工作区：{resolved}", L_OK)
    sid = result.get("session_id")
    if sid:
        # 语义可见：切工作区 = 重装配 + **新会话**（原会话如有内容已随轮次
        # 保存；无输入的空 pending 会话不落盘）
        ctx.emit(f"  新会话：{sid} （原会话已收口——`/sessions resume` 可返回）", L_DIM)
    rebuilt = ", ".join(str(x) for x in (result.get("rebuilt") or []))
    if rebuilt:
        ctx.emit(f"  已重建：{rebuilt}", L_DIM)
    not_rebuilt: list[str] = []
    for item in result.get("not_rebuilt") or []:
        if isinstance(item, dict):
            name = str(item.get("item") or "")
            reason = str(item.get("reason") or "")
            not_rebuilt.append(f"{name}（{reason}）" if reason else name)
        else:
            not_rebuilt.append(str(item))
    if not_rebuilt:
        # 诚实边界（重建实现显式列出未重建项，不假装全量生效）
        ctx.emit(f"  未重建（下次启动生效）：{', '.join(not_rebuilt)}", L_WARN)
    preserved: list[str] = []
    for item in result.get("preserved") or []:
        if isinstance(item, dict):
            name = str(item.get("item") or "")
            state = str(item.get("state") or "")
            preserved.append(f"{name}={state}" if state else name)
        else:
            preserved.append(str(item))
    if preserved:
        ctx.emit(f"  保留：{', '.join(preserved)}", L_DIM)
    queue = str(result.get("queue") or "")
    if queue:
        ctx.emit(f"  队列：{'已清空' if queue == 'cleared' else '保留'}",
                 L_DIM)
    return CommandResult.ok_result()


def cmd_cd(ctx: CommandContext, arg: str) -> CommandResult:
    """/cd <路径> —— 切换工作区（**未登记目录拒绝**；缺参给用法）。"""
    raw = path_rest(arg or "")
    if raw is None:
        ctx.emit("引号未闭合——请补全引号后重试", L_ERR)
        return CommandResult.user_error("unexpected_argument", "")
    if not raw:
        ctx.emit("用法：/cd <路径>（未登记目录需先 `/workspace add <路径>`；"
                 "查看当前用 `/pwd`）", L_ERR)
        return CommandResult.user_error("missing_value", "")
    # 相对路径按**当前生效工作区**解析（2026-10-20 真实 CLI 测试）：此前原样交给
    # `resolve_work_dir`，其默认分支取**进程 cwd** ⇒ 在别的目录启动 CLI 时 `/cd .`
    # 会把工作区切到启动目录（实测：harness 里 `/cd .` 切到了仓库根）——语义错且会
    # 静默切到非预期目录。绝对路径与 `~` 不变（交给 `resolve_work_dir` 单源处理）。
    if not os.path.isabs(os.path.expanduser(raw)):
        raw = os.path.join(ctx.work_dir or os.getcwd(), raw)
    return switch_and_report(ctx, raw)
