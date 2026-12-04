"""运行控制命令——沙箱模式 `/sandbox` 与中断 `/cancel`（2026-10-02 命令面补全 · 矩阵收尾）。

§三 缺失能力矩阵收尾两行：
- **沙箱模式**：此前命令面无入口（仅启动参数 `[sandbox].mode` / toml `[sandbox] mode`）——
  本命令补显示与**运行期切换**（切换 = 重建沙箱 + 工具面同名幂等重注册——
  与 `ProductRuntime.rebind_sandbox` 同构；无切换钩子的面**可见拒绝**，不静默）。
- **中断/取消**：按"待证"原则做**最小面**——`/cancel` 映射既有取消通道
  （`AgentLoop.cancel()`——与 REPL Ctrl+C 同源；不新造取消机制）。

职责边界：本模块只做命令语义（解析/展示/调钩子）；沙箱构建在
`product.orch.sandbox_policy.build_sandbox`（单源）；取消实现在 `core.loop`。

2026-11-13（OUT-000240）三级语义：
    /sandbox                 -> 状态摘要（与 /sandbox status 同源）
    /sandbox status          -> requested / effective / 来源 / 写回目标 / 降级
    /sandbox mode <mode>     -> 校验 + 写回 [sandbox].mode + 重建 + 工具视图跟随

模式唯一取值集在 `core.sandbox.SANDBOX_MODES`（本模块不再自持副本）。
"""

from __future__ import annotations

import os

from deeparche.core.command_grammar import CommandResult
from deeparche.core.sandbox import SANDBOX_MODES
from deeparche.product.orch.actions.base import (
    L_DIM,
    L_ERR,
    L_INFO,
    L_OK,
    L_WARN,
    CommandContext,
)

_USAGE = ("用法: /sandbox [status | mode <"
          + "|".join(SANDBOX_MODES) + ">]")

#: 钩子结果里"未提供 runner 对象"的哨兵（区别于显式 None = shell 直连）。
_UNSET = object()

#: 配置回滚哨兵：`get("sandbox.mode", _MISSING)` 的默认值（缺失与 None 区分）。
_ROLLBACK_MISSING = object()


def _restore_sandbox_mode(mgr, before) -> tuple[bool, str]:
    """把 `[sandbox].mode` 恢复到切换前（缺失 == 缺失；回读必须一致）。

    Returns:
        (成功?, 失败原因)
    """
    try:
        if before is _ROLLBACK_MISSING:
            mgr.unset("sandbox.mode")
            back = mgr.get("sandbox.mode", _ROLLBACK_MISSING)
            if back is not _ROLLBACK_MISSING:
                return False, f"回读仍有值 {back!r}"
        else:
            res = mgr.set("sandbox.mode", before)
            if not res.get("verified"):
                return False, f"回读不一致 {res.get('readback')!r}"
        return True, ""
    except Exception as exc:  # noqa: BLE001 —— 回滚失败必须可见（不吞）
        return False, f"{type(exc).__name__}: {exc}"


def _effective_runner_label(runner) -> str:
    """执行器展示名（Docker 降级时显示实际回落的执行器）。"""
    if runner is None:
        return "无（shell 直连）"
    if getattr(runner, "_degraded", False):
        fallback = getattr(runner, "_fallback", None)
        name = type(fallback).__name__ if fallback is not None else "fallback"
        return f"{name}（Docker 降级）"
    return type(runner).__name__


def _degraded_text(requested: str, runner, effective: str) -> str:
    """降级原因（无降级 → "无"）。"""
    if runner is None:
        return "沙箱不可用——shell 直连（[sandbox].failure 决定降级策略）"
    if getattr(runner, "_degraded", False):
        return f"Docker 不可用——已降级为 {effective}"
    if requested == "auto" and effective != "DockerSandbox":
        return "Docker 不可用——auto 已回落进程级"
    return "无"


def _config_target(ctx: CommandContext) -> str:
    """配置写回目标（与 `/sandbox mode` 写盘同一 builder；解析失败可见）。"""
    try:
        from deeparche.product.orch.config import config_write_target

        return str(config_write_target(getattr(ctx, "work_dir", "") or "."))
    except Exception as exc:  # noqa: BLE001 —— 展示失败不阻断 status
        return f"解析失败（{type(exc).__name__}: {exc}）"


def _emit_status(ctx: CommandContext) -> CommandResult:
    """状态摘要（requested / effective / 来源 / 写回目标 / 降级）。"""
    requested = str(getattr(ctx, "sandbox_mode", "") or "auto")
    runner = getattr(ctx, "sandbox_runner", None)
    if runner is not None:
        effective = _effective_runner_label(runner)
    else:
        effective = (str(getattr(ctx, "sandbox_effective", "") or "")
                     or "无（shell 直连）")
    source = (str(getattr(ctx, "sandbox_source", "") or "")
              or "未知（本面未提供来源）")
    ctx.emit(f"  沙箱模式: requested={requested} · effective={effective}", L_INFO)
    ctx.emit(f"  模式来源: {source}", L_DIM)
    ctx.emit(f"  配置写回目标: {_config_target(ctx)}", L_DIM)
    degraded = _degraded_text(requested, runner, effective)
    ctx.emit(f"  降级原因: {degraded}", L_WARN if degraded != "无" else L_DIM)
    ctx.emit("  切换: /sandbox mode <模式>（运行期生效 + 写回 [sandbox].mode）",
             L_DIM)
    return CommandResult.ok_result()


def _apply_mode(ctx: CommandContext, mode: str) -> CommandResult:
    """切换 + 持久化（写配置失败 ⇒ **不切换**，不假装成功）。"""
    if mode not in SANDBOX_MODES:
        ctx.emit(f"未知沙箱模式: {mode!r}——可用: {' / '.join(SANDBOX_MODES)}",
                 L_ERR)
        return CommandResult.user_error("invalid_choice", "")
    rebind = getattr(ctx, "rebind_sandbox", None)
    if not callable(rebind):
        # 可见失败（与 /cd 无钩子同语义——不假装已切换）
        ctx.emit("本面暂不支持运行期切换沙箱——请配置 [sandbox].mode "
                 "或在支持切换的宿主使用 /sandbox mode", L_ERR)
        return CommandResult.user_error("unsupported", "")
    work_dir = getattr(ctx, "work_dir", "") or os.getcwd()
    target = _config_target(ctx)
    before = _ROLLBACK_MISSING
    before_known = False
    mgr = None
    try:
        from deeparche.product.orch.config import config_write_target
        from deeparche.product.orch.config_manager import ConfigManager

        write_target = config_write_target(work_dir)
        mgr = ConfigManager(write_target)
        before = mgr.get("sandbox.mode", _ROLLBACK_MISSING)
        before_known = True
        res = mgr.set("sandbox.mode", mode)
    except Exception as exc:  # noqa: BLE001 —— 写盘失败必须可见且不切换
        # set 可能在写入**之后**抛错（回读/编码等）；只要 before 已取到，
        # 就必须尝试恢复，不能只看"调用抛错"就假定文件未变。
        if mgr is not None and before_known:
            restored, why = _restore_sandbox_mode(mgr, before)
            prefix = ("配置已回滚" if restored
                      else f"配置回滚失败：{why}")
        else:
            prefix = "配置读取失败"
        ctx.emit(f"未切换：配置写入失败（{prefix}）："
                 f"{type(exc).__name__}: {exc}", L_ERR)
        return CommandResult.user_error("config_write_failed", "")
    if not res.get("verified"):
        # verified=False ⇒ 文件**已经写入**但回读不一致；必须回滚 before
        restored, why = _restore_sandbox_mode(mgr, before)
        prefix = ("配置已回滚" if restored
                  else f"配置回滚失败：{why}")
        ctx.emit(f"未切换：配置回读不一致（{prefix}；目标 {target}）："
                 f"readback={res.get('readback')!r}", L_ERR)
        return CommandResult.user_error("config_readback_mismatch", "")
    try:
        result = rebind(mode) or {}
        if result.get("ok") is False:
            # 统一走异常分支：异常/ok=False 都是"重建失败"，配置必须回滚
            raise RuntimeError(str(result.get("error") or "hook 返回 ok=False"))
    except Exception as exc:  # noqa: BLE001 —— 重建失败 ⇒ 回滚配置、不切换
        restored, why = _restore_sandbox_mode(mgr, before)
        prefix = ("配置已回滚" if restored
                  else f"配置回滚失败：{why}")
        ctx.emit(f"未切换：沙箱重建失败（{prefix}）："
                 f"{type(exc).__name__}: {exc}", L_ERR)
        return CommandResult.user_error("sandbox_rebind_failed", "")

    ctx.sandbox_mode = mode
    runner_obj = result.get("runner_object", _UNSET)
    if runner_obj is not _UNSET:
        ctx.sandbox_runner = runner_obj
        # 有对象时以**实际执行器**为准（Docker 不可用 ⇒ DockerSandbox 内部
        # 降级为 SubprocessSandbox——回执不得只报构建类名而掩盖降级）。
        ctx.sandbox_effective = _effective_runner_label(runner_obj)
    else:
        ctx.sandbox_effective = str(
            result.get("runner")
            or _effective_runner_label(getattr(ctx, "sandbox_runner", None)))
    # 配置来源语义：运行期命令已把请求写回 [sandbox].mode（与启动期来源区分）
    ctx.sandbox_source = "运行期命令（已写回 [sandbox].mode）"
    # **服务面/CLI 同源**：钩子返回的新视图必须回到命令上下文；否则服务面
    # `sync_from_context` 会用命令开始时的旧 `ctx.tools` 覆盖 components.tools。
    view = result.get("view")
    if view is not None:
        ctx.tools = view
        if getattr(ctx, "loop", None) is not None:
            ctx.loop.tools = view
    cfg = getattr(ctx, "toml_config", None)
    if isinstance(cfg, dict):
        sec = cfg.get("sandbox")
        if not isinstance(sec, dict):
            sec = {}
            cfg["sandbox"] = sec
        sec["mode"] = mode

    ctx.emit(f"  已切换沙箱: {mode}（执行器 {ctx.sandbox_effective}）", L_OK)
    if res.get("backup"):
        ctx.emit(f"  配置备份: {res['backup']}", L_DIM)
    ctx.emit(f"  已写回: {target} → [sandbox] mode = {mode!r}", L_DIM)
    if getattr(ctx, "sandbox_runner", None) is None and not result.get("runner"):
        ctx.emit("  ⚠ 沙箱不可用——shell 直连（配置 [sandbox].failure 决定降级策略）",
                 L_DIM)
    return CommandResult.ok_result()


def cmd_sandbox(ctx: CommandContext, arg: str) -> CommandResult:
    """/sandbox [status | mode <模式>] —— 状态摘要 / 切换并写回配置。

    解析在 handler 内完成（与 `/goal` `/mcp` 同一模型——不新增命令树框架）；
    补全声明见 `product/orch/command_args.py` 的 `sandbox_args` / `sandbox_modes`。
    """
    from deeparche.core.command_grammar import has_unclosed_quote, tokenize
    _tokens = tokenize(arg or "")
    if has_unclosed_quote(_tokens):
        ctx.emit("引号未闭合——请补全引号后重试", L_ERR)
        return CommandResult.user_error("unexpected_argument", "")
    tokens = [t.value for t in _tokens]
    head = tokens[0].lower() if tokens else ""
    if not tokens or head in ("status", "show", "?"):
        if len(tokens) > 1:
            ctx.emit(_USAGE, L_ERR)
            return CommandResult.user_error("unexpected_argument", "")
        return _emit_status(ctx)
    if head == "mode":
        if len(tokens) != 2:
            ctx.emit(_USAGE, L_ERR)
            return CommandResult.user_error("missing_value", "")
        return _apply_mode(ctx, tokens[1].lower())
    # 开发期零兼容：直接 `/sandbox <模式>` 旧路径已删除（三级结构唯一）
    ctx.emit(f"未知子命令: {tokens[0]!r}——{_USAGE}", L_ERR)
    return CommandResult.user_error("unknown_subcommand", "")


def cmd_cancel(ctx: CommandContext, arg: str) -> CommandResult:
    """/cancel —— 中断当前回合（映射既有取消通道——与 Ctrl+C 同源）。"""
    loop = getattr(ctx, "loop", None)
    if loop is None or not hasattr(loop, "cancel"):
        ctx.emit("无进行中的回合可中断（本面未接运行环）", L_ERR)
        return CommandResult.user_error("unavailable", "")
    loop.cancel()
    ctx.emit("  已请求中断当前回合（尽力终止；工具调用完成后生效）", L_OK)
    return CommandResult.ok_result()
