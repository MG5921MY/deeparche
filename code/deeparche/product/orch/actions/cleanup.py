"""/cleanup —— 请求投影历史清理（PLAN-000073 / PLAN-000429）。

固定位置语法（当前命令面没有通用 flag parser——REPORT-000050）：

    /cleanup status
    /cleanup preview media before_current
    /cleanup preview tool_results older_than:12
    /cleanup preview reasoning older_than:12
    /cleanup apply  all before_current        # all = 当前 manual_categories
    /cleanup restore <op-id>

`preview` 不写事件；`apply` 落 `sys_context_cleanup`；`restore` 落
`sys_context_restore`。op-id 第一版手动复制（不做分支感知补全）。

selector 语义（PLAN-000429）：
- 能力全集 = core `CATEGORIES`（media/tool_results/reasoning）；
- `manual_categories` 是手动执行白名单（默认三类；显式 list = 替换默认）；
- 显式类别不在 `manual_categories` 中 → 可见拒绝；
- `all` = 当前 `manual_categories`，不是能力全集；
- `manual_categories=[]` → 明确“未启用手动类别”。
"""

from __future__ import annotations

from deeparche.core.command_grammar import CommandResult, has_unclosed_quote, tokenize
from deeparche.core.request_cleanup import CATEGORIES
from deeparche.product.orch.actions.base import (
    L_DIM,
    L_ERR,
    L_INFO,
    L_OK,
    L_WARN,
    CommandContext,
)


def _manual_categories(ctx: CommandContext) -> tuple[str, ...]:
    """当前手动白名单（无 cleanup settings 时为空——由调用方可见报错）。"""
    context = getattr(ctx, "context", None)
    settings = getattr(context, "cleanup_settings", None)
    if settings is None:
        return ()
    return tuple(settings.manual_categories)


def _usage(ctx: CommandContext) -> str:
    """USAGE 按当前 `manual_categories` 动态显示（PLAN-000429）。"""
    manual = _manual_categories(ctx)
    if manual:
        cats = "<" + "|".join((*manual, "all")) + ">"
        body = (f"preview {cats} <before_current|older_than:N> | "
                f"apply {cats} <before_current|older_than:N>")
    else:
        body = ("preview/apply 未启用（[context.cleanup].manual_categories "
                "为空——未启用手动类别）")
    return f"用法：/cleanup status | {body} | restore <op-id>"


def _parse_categories(ctx: CommandContext,
                      token: str) -> tuple[str, ...]:
    """解析类别；`all` 展开为**当前** manual_categories（不并集能力全集）。"""
    text = str(token or "").strip().lower()
    if text == "all":
        return _manual_categories(ctx)
    if text not in CATEGORIES:
        raise ValueError(
            f"未知清理类别：{token!r}（只能是 {' / '.join(CATEGORIES)} / all）")
    return (text,)


def _parse_scope(token: str) -> tuple[str, int]:
    text = str(token or "").strip()
    if text == "before_current":
        return "before_current", 0
    if text.startswith("older_than:"):
        raw = text.split(":", 1)[1]
        try:
            n = int(raw)
        except ValueError as exc:
            raise ValueError(
                f"older_than 需要非负整数：{raw!r}") from exc
        if n < 0:
            raise ValueError(f"older_than 需要 >= 0：{n}")
        return "older_than_turns", n
    raise ValueError(
        f"未知清理范围：{token!r}（只能是 before_current / older_than:N）")


def _emit_status(ctx: CommandContext, *, ids_only: bool = False) -> CommandResult:
    context = getattr(ctx, "context", None)
    if context is None or not hasattr(context, "cleanup_status"):
        if not ids_only:
            ctx.emit("  当前上下文不支持 /cleanup（缺少 cleanup 能力）", L_ERR)
        return CommandResult.user_error("unavailable", "")
    status = context.cleanup_status()
    if ids_only:
        for item in list(status.get("active") or []):
            if isinstance(item, dict) and item.get("op_id"):
                ctx.emit(str(item["op_id"]), L_INFO)
        return CommandResult.ok_result()
    ctx.emit(
        "  清理开关: " + ("enabled" if status.get("enabled") else "disabled")
        + "（[context.cleanup].enabled）", L_INFO)
    _manual = (", ".join(status.get("manual_categories") or [])
               or "（未启用手动类别）")
    ctx.emit("  手动类别: " + _manual, L_DIM)
    ctx.emit(
        "  自动模式: " + str(status.get("auto_mode"))
        + "（类别 " + ", ".join(status.get("auto_categories") or [])
        + "；older_than_turns="
        + str(status.get("auto_older_than_turns")) + "）", L_DIM)
    active = list(status.get("active") or [])
    if not active:
        ctx.emit("  active cleanup: 无", L_DIM)
        return CommandResult.ok_result()
    ctx.emit(f"  active cleanup: {len(active)} 条", L_INFO)
    for item in active:
        ctx.emit(
            f"    {item['op_id']} | "
            f"{'/'.join(item.get('categories') or [])} | "
            f"{item.get('scope')} | {item.get('targets')} 处 | "
            f"{item.get('before_bytes')}→{item.get('after_bytes')} bytes"
            + (" | cache_cold" if item.get("cache_cold") else ""),
            L_DIM)
    return CommandResult.ok_result()


def _manual_allowed(ctx: CommandContext, categories: tuple[str, ...]) -> bool:
    context = getattr(ctx, "context", None)
    settings = getattr(context, "cleanup_settings", None)
    if settings is None:
        ctx.emit("  当前上下文不支持 /cleanup（缺少 cleanup settings）", L_ERR)
        return False
    if not settings.enabled:
        ctx.emit(
            "  cleanup disabled（[context.cleanup].enabled=false）——"
            "请求投影不应用 active cleanup（总开关）；手动清理不可用；"
            "status/restore 仍可查看/撤销已有规则", L_ERR)
        return False
    allowed = set(settings.manual_categories)
    bad = [cat for cat in categories if cat not in allowed]
    if bad:
        ctx.emit(
            "  下列类别未在 manual_categories 中启用："
            + ", ".join(bad), L_ERR)
        return False
    return True


def _emit_plan(ctx: CommandContext, plan, *, applied: bool) -> CommandResult:
    if not plan.targets:
        ctx.emit("  没有可清理的历史目标（当前回合/最近回合受保护）", L_DIM)
        return CommandResult.ok_result()
    if applied:
        ctx.emit(
            f"  已应用 cleanup: {plan.op_id} | {len(plan.targets)} 处 | "
            f"{plan.before_bytes}→{plan.after_bytes} bytes", L_OK)
    else:
        ctx.emit(
            f"  预览（不写事件）: {len(plan.targets)} 处 | "
            f"{plan.before_bytes}→{plan.after_bytes} bytes", L_INFO)
        for target in plan.targets:
            ctx.emit(
                f"    {target.event_id}:p{target.part_index} | "
                f"{target.category} | {target.reason} | "
                f"{target.original_bytes} bytes", L_DIM)
    ctx.emit(
        "  缓存: " + ("历史前缀将从首个变更点失效（cache cold）"
                     if plan.cache_cold else "未改变历史前缀"),
        L_WARN if plan.cache_cold else L_DIM)
    if applied:
        ctx.emit(f"  恢复: /cleanup restore {plan.op_id}", L_DIM)
    return CommandResult.ok_result()


def cmd_cleanup(ctx: CommandContext, arg: str) -> CommandResult:
    """/cleanup [status|preview|apply|restore]（固定位置参数）。"""
    raw = (arg or "").strip()
    _tokens = tokenize(raw)
    if has_unclosed_quote(_tokens):
        ctx.emit("引号未闭合——请补全引号后重试", L_ERR)
        return CommandResult.user_error("unexpected_argument", "")
    parts = [token.value for token in _tokens]
    if not parts or parts[0].lower() == "status":
        extra = parts[1:] if parts else []
        if any(v != "--ids" for v in extra):
            ctx.emit(_usage(ctx), L_ERR)
            return CommandResult.user_error("unexpected_argument", "")
        return _emit_status(ctx, ids_only=("--ids" in extra))

    sub = parts[0].lower()
    if sub == "restore":
        if len(parts) != 2:
            ctx.emit(_usage(ctx), L_ERR)
            return CommandResult.user_error("missing_value", "")
        context = getattr(ctx, "context", None)
        if context is None or not hasattr(context, "cleanup_restore"):
            ctx.emit("  当前上下文不支持 /cleanup restore", L_ERR)
            return CommandResult.user_error("unavailable", "")
        try:
            plan = context.cleanup_restore(parts[1])
        except ValueError as exc:
            ctx.emit(f"  {exc}", L_ERR)
            return CommandResult.user_error("invalid_argument", "")
        ctx.emit(f"  已恢复 cleanup: {plan.op_id}", L_OK)
        return CommandResult.ok_result()

    if sub not in ("preview", "apply"):
        ctx.emit(_usage(ctx), L_ERR)
        return CommandResult.user_error("unknown_subcommand", "")
    if len(parts) != 3:
        ctx.emit(_usage(ctx), L_ERR)
        return CommandResult.user_error("missing_value", "")
    try:
        categories = _parse_categories(ctx, parts[1])
        scope, older = _parse_scope(parts[2])
    except ValueError as exc:
        ctx.emit(f"  {exc}", L_ERR)
        return CommandResult.user_error("invalid_argument", "")
    if not _manual_allowed(ctx, categories):
        return CommandResult.user_error("disallowed", "")
    if not categories:
        ctx.emit(
            "  [context.cleanup].manual_categories 为空——未启用手动类别；"
            "显式配置类别后才能执行 /cleanup", L_ERR)
        return CommandResult.user_error("disallowed", "")
    context = getattr(ctx, "context", None)
    if context is None or not hasattr(context, "cleanup_plan"):
        ctx.emit("  当前上下文不支持 /cleanup", L_ERR)
        return CommandResult.user_error("unavailable", "")
    try:
        plan = context.cleanup_plan(
            categories=categories, scope=scope,
            older_than_turns=older, reason="manual")
        if sub == "apply" and plan.targets:
            context.apply_cleanup_plan(plan)
    except ValueError as exc:
        ctx.emit(f"  {exc}", L_ERR)
        return CommandResult.user_error("invalid_argument", "")
    return _emit_plan(ctx, plan, applied=(sub == "apply"))
