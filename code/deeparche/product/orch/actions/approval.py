"""审批域命令——`/approval`（2026-09-29 三端同源接线）。

用户实测：权限侧早已具备三种审批形态（完全权限 / reviewer 模型自动 / 人工），
但 **CLI 与 WebUI 都没有命令可切换**——只能改配置文件。本命令是唯一入口：
注册表一条 `CommandDef` → CLI 交互 · CLI `--exec "/approval xx"` · WebUI 命令面板
与 `POST /api/command` 全部同源到达（无第二套实现）。

语义单源：`product/orch/approval_modes.py`（模式词汇/覆盖表/状态渲染）。
- `full`   完全权限（不审批——未命中规则直接放行；**显式 deny 仍拒绝**）
- `reviewer` 模型自动审批（仅"未命中规则的 ask"交 reviewer；未配置 → 可见告警 + 退回 ask）
- `manual` 人工审批（未命中规则的 ask 交用户确认）
- `status` 显示当前模式与来源（无参默认），并展示两个正交开关：
  工具权限审批（`[approval] tool_confirmation`）与命令确认
  （`[approval] command_confirmation`）；两个开关互不影响
- `config` 清除会话覆盖，回到配置文件语义

范围与持久化（2026-09-30 变更——用户反馈"切换审批模式配置文件不同步"）：
- `/approval <模式>` **会写盘**到**配置来源层**的两个域真源（读写同址；2026-10-03
  来源统一）：`permissions.toml` 的 `[approval] tool_confirmation` +
  `deeparche.toml` 的 `[model_calls.reviewer] enabled`——来源层是项目本地级
  `./.deeparche/` 或用户全局级 `~/.deeparche/`（首个"有配置"的层；无配置时创建点
  为用户级）。命令输出会逐条打印实际写入的文件路径；**不跨层、不另建文件**。
- checker 在**决策时**按 effective mode 选择 base（on/off），不会冻结启动值；
  命令同时 `set_mode` 覆盖表，覆盖穿透 loop 重建，重启后仍由落盘配置生效；
- 落盘前对 reviewer 做 **provider 预校验**：不可用则**拒写**
  （否则下次装配会直接崩——实测风险，见设计报告 §2.6）；
- 写盘后**回读校验**，被更高优先级键压过时**可见报错**（不静默）。
"""

from __future__ import annotations

import os

from deeparche.core.command_grammar import CommandResult
from deeparche.product.orch.actions.base import (
    L_DIM,
    L_ERR,
    L_INFO,
    L_OK,
    CommandContext,
)


def _command_confirmation_line(work_dir: str) -> str:
    """命令确认开关状态行（单源读取；`/approval status` 展示）。"""
    from deeparche.product.orch.approval import command_confirmation_enabled

    enabled = command_confirmation_enabled(work_dir)
    return (f"命令确认：{'开启' if enabled else '关闭'}"
            f"（[approval] command_confirmation="
            f"{'true' if enabled else 'false'}）")


def cmd_approval(ctx: CommandContext, arg: str) -> CommandResult:
    """/approval [status|mode ...|presenter ...] —— 审批模式单源切换 + 落盘。

    六步（2026-09-30 起"切换即落盘"，修用户反馈的"配置文件不同步"）：
    ① `normalize` 归一（未知值可见报错）→ ② `persist_mode` **预校验 + 写盘**
    （reviewer 缺 provider 时**拒写**，避免下次装配崩）→ ③ **回读校验**
    （被其它键压过 → 可见报错，不静默）→ ④ `set_mode`（进程内即时生效）
    → ⑤ 输出"已落盘 + 即刻生效"+ 文件路径 → ⑥ 语义提示（full 下 deny 仍拒绝）。
    """
    from deeparche.core.command_grammar import has_unclosed_quote, tokenize
    from deeparche.product.orch import approval_modes as modes
    from deeparche.product.orch import approval_presenters as pres

    work_dir = ctx.work_dir or os.getcwd()
    _tokens = tokenize(arg or "")
    if has_unclosed_quote(_tokens):
        ctx.emit("引号未闭合——请补全引号后重试", L_ERR)
        return CommandResult.user_error("unexpected_argument", "")
    parts = [t.value for t in _tokens]
    sub = (parts[0].lower() if parts else "")
    sub_arg = (parts[1].lower() if len(parts) > 1 else "")

    if sub == "presenter":
        if not sub_arg or sub_arg in ("status", "show", "?"):
            ctx.emit(pres.describe(work_dir), L_INFO)
            return CommandResult.ok_result()
        if sub_arg == "reset":
            pres.clear_presenter(work_dir)
            ctx.emit(f"审批展示方：已清除会话覆盖 → {pres.describe(work_dir)}", L_OK)
            return CommandResult.ok_result()
        try:
            value = pres.normalize(sub_arg)
        except ValueError as exc:
            ctx.emit(str(exc), L_ERR)
            return CommandResult.user_error("invalid_choice", "")
        pres.set_presenter(work_dir, value)
        plan = pres.resolve(work_dir)
        ctx.emit(f"审批展示方：{plan.describe()}（本次会话即刻生效）", L_OK)
        bad = pres.local_unavailable(plan)
        if bad:
            ctx.emit(f"⚠ {bad}", L_ERR)
            return CommandResult.user_error("unavailable", "")
        return CommandResult.ok_result()

    if not sub or sub == "status":
        ctx.emit(modes.describe(work_dir), L_INFO)
        ctx.emit(_command_confirmation_line(work_dir), L_INFO)
        ctx.emit(pres.describe(work_dir), L_INFO)
        return CommandResult.ok_result()

    if sub != "mode":
        ctx.emit("用法：/approval status | mode <full|reviewer|manual|status|reset>"
                 " | presenter <auto|local|bus|status|reset>", L_ERR)
        return CommandResult.user_error("unknown_subcommand", "")

    if not sub_arg or sub_arg == "status":
        ctx.emit(modes.describe(work_dir), L_INFO)
        return CommandResult.ok_result()
    if sub_arg == "reset":
        had = modes.get_mode(work_dir)
        modes.clear_mode(work_dir)
        eff = modes.effective_mode(work_dir)
        if had is None:
            ctx.emit(f"审批模式：本就来自配置文件 → {modes.label(eff)} [{eff}]", L_OK)
        else:
            ctx.emit(f"审批模式：已恢复配置文件语义 → {modes.label(eff)} [{eff}]",
                     L_OK)
        return CommandResult.ok_result()

    try:
        mode = modes.normalize(sub_arg)
    except ValueError as exc:
        ctx.emit(str(exc), L_ERR)
        return CommandResult.user_error("invalid_choice", "")

    # ② 预校验 + 写盘（reviewer 不可用 → 拒写并说明原因）
    try:
        # 未配 [model_calls.reviewer].provider → 继承**当前对话供应商**
        # （用户 2026-09-30 语义；provider 仅用于"指定别的运营商"）
        res = modes.persist_mode(work_dir, mode,
                                 provider=getattr(ctx, "provider", "") or "")
    except ValueError as exc:
        ctx.emit(f"未切换：{exc}", L_ERR)
        return CommandResult.user_error("invalid_configuration", "")
    except Exception as exc:                    # noqa: BLE001 —— 写盘失败须可见
        ctx.emit(f"未切换：配置写入失败（{type(exc).__name__}: {exc}）", L_ERR)
        return CommandResult.user_error("config_write_failed", "")

    # ③ 回读校验：写完了 ≠ 生效（可能有更高优先级的键压过）
    if not res.get("verified"):
        ctx.emit(f"⚠️ 已写入但**回读不一致**（当前配置推导 = {res.get('readback')}）"
                 f"——可能有更高优先级配置压过，请检查：", L_ERR)
        for line in res.get("written") or []:
            ctx.emit(f"    {line}", L_DIM)
        return CommandResult.user_error("config_readback_mismatch", "")

    # ④ 进程内即时生效（决策闭包调用时读覆盖表并选择 base——不冻结装配期值）
    modes.set_mode(work_dir, mode)

    # ⑤ 输出：已落盘 + 即刻生效 + 文件路径
    ctx.emit(f"审批模式：{modes.label(mode)}  [{mode}]（**已落盘 + 即刻生效**）", L_OK)
    for line in res.get("written") or []:
        ctx.emit(f"  {line}", L_DIM)

    # ⑥ 语义提示
    if mode == modes.MODE_FULL:
        ctx.emit("  提示：未命中规则 → 直接放行；**显式 deny 规则仍然拒绝**"
                 "（完全权限 = 不弹审批，不是拆护栏；实测见 approval_modes 注释）",
                 L_DIM)
    elif mode == modes.MODE_REVIEWER:
        ctx.emit("  提示：仅「未命中规则的 ask」交 reviewer 判定；provider 已通过"
                 "**落盘前预校验**（不可用会被拒写——避免下次装配失败）", L_DIM)
    else:
        ctx.emit("  提示：未命中规则的调用进入人工确认（CLI 交互 / WebUI 审批卡）",
                 L_DIM)
    ctx.emit("  范围：写入**配置来源层**（上面两条路径即工作区——读写同址）；"
             "重启后仍然生效 · `config` 恢复为「读配置文件」语义", L_DIM)
    return CommandResult.ok_result()
