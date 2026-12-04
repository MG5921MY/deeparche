"""命令辅助——时间格式化 / 消息规范化 / 成本与历史行。

S3 2026-09-12 自 actions.py 拆分；供会话/智能体/回滚各命令域复用。
"""

from __future__ import annotations

from typing import Any

from deeparche.product.orch.actions.base import (
    CommandContext,
    L_DIM,
    L_ERR,
    current_events,
)


def fmt_message_count(meta: Any) -> str:
    """会话消息数三态（A1 对话 turn）：精确 N / 估算 `~N` / 不可得 `—`。"""
    try:
        n = int(getattr(meta, "message_count", 0) or 0)
    except (TypeError, ValueError):
        n = -1
    if n < 0:
        return "—"
    if getattr(meta, "count_is_estimate", False):
        return f"~{n}"
    return str(n)


def _current_model_efforts(ctx: CommandContext) -> tuple:
    """当前模型的可用思考档位（模型级配置 > 官方默认）。

    模型切换后 adapter.model 即新模型——命令/恢复全部按此解析。
    """
    from deeparche.llm.adapter import THINKING_EFFORTS
    from deeparche.orch.model_config import resolve_model_config
    # 2026-10-19：不再把会话已解析值当 `cli` 覆盖传（同 agent.py 的装配遗漏——
    # `cli` 契约是"None = 未显式指定"）；本函数只读 `thinking_efforts`，该键
    # 本就不受这几个覆盖影响，改为空覆盖以保持语义正确
    model = getattr(ctx.components.llm.adapter, "model", None) or ctx.model or ""
    return resolve_model_config(
        model, ctx.toml_config, {},
        model_map=getattr(getattr(ctx, "active_spec", None), "model_map", None),
    ).get("thinking_efforts") or THINKING_EFFORTS


def fmt_session_time(ts: float) -> str:
    """会话时间戳 → 可读格式（对齐 Kilo Locale.datetime 风格）。

    - 1 小时内：相对时间（"5 分钟前"）
    - 今天：HH:MM；今年：MM-DD HH:MM；更早：YYYY-MM-DD
    """
    import time
    now = time.time()
    t = time.localtime(ts)
    if now - ts < 3600:
        mins = max(1, int((now - ts) // 60))
        return f"{mins} 分钟前"
    if time.localtime(now).tm_yday == t.tm_yday:
        return time.strftime("%H:%M", t)
    if time.localtime(now).tm_year == t.tm_year:
        return time.strftime("%m-%d %H:%M", t)
    return time.strftime("%Y-%m-%d", t)


def resolve_session_id(ctx: CommandContext, sessions: list, ref: str, *,
                       action: str = "选择会话",
                       allow_missing: bool = False) -> tuple[str, str]:
    """解析会话引用：**只接受完整 ID**。

    非完整 ID（包括唯一前缀）不自动选择：列出 `名称 | id | last_active`
    候选并返回错误，由用户显式改用完整 ID。多匹配同样列候选失败。

    `allow_missing=True` 仅用于后续原语会自行校验存在性的读取/复制路径
    （resume/copy）；改名/删除保持未命中即拒绝，避免对不存在会话做确认。
    返回 `(session_id, error_code)`；成功时 error_code 为空串。
    """
    ref = str(ref or "").strip()
    exact = next(
        (s for s in sessions
         if str(getattr(s, "session_id", "") or "") == ref),
        None)
    if exact is not None:
        return ref, ""

    matches = [
        s for s in sessions
        if ref and str(getattr(s, "session_id", "") or "").startswith(ref)
    ]
    if not matches:
        if allow_missing:
            return ref, ""
        ctx.emit(f"  未找到会话: {ref}（会话不存在；用 /sessions list 查看 id）",
                 L_ERR)
        return "", "not_found"

    ctx.emit(f"  {action}需要完整会话 id：{ref} 匹配 {len(matches)} 个候选",
             L_ERR)
    for s in matches:
        sid = str(getattr(s, "session_id", "") or "")
        name = str(getattr(s, "name", "") or "") or "（未命名）"
        try:
            ts = float(getattr(s, "last_active", 0) or 0)
        except (TypeError, ValueError):
            ts = 0.0
        ctx.emit(f"    {name} | {sid} | {fmt_session_time(ts)}", L_DIM)
    ctx.emit("  请使用完整 id 重试（唯一前缀也不会自动选择）。", L_DIM)
    return "", ("ambiguous" if len(matches) > 1 else "incomplete_id")


def __getattr__(name: str) -> object:
    """模块级懒再导出（2026-09-14）：`_normalize_messages` 已迁至
    `product/orch/restore.normalize_messages`（三入口单源）——旧私有名
    保持可用（PEP 562，避免 helpers 导入面变重）。"""
    if name == "_normalize_messages":
        from deeparche.product.orch.restore import normalize_messages
        return normalize_messages
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

def _cost_rows(ctx: CommandContext, msgs: list[dict]) -> dict[str, str]:
    """从 UsageLedger 重放历史逐轮成本行（P1-5 2026-10-21）。

    返回 `{assistant event_id: 行文本}`；不再读取 messages 里的
    `tokens` / `tokens_last` 字段——历史成本唯一来源 = Context UsageLedger。
    命令层持有实时 pricing/window/multimodal，展示层按 event_id 取行。
    """
    tracker = ctx.cost_tracker
    context = getattr(ctx, "context", None)
    records = (context.usage_records()
               if context is not None
               and callable(getattr(context, "usage_records", None)) else {})
    if tracker is None or not records:
        return {}
    from deeparche.llm.pricing import CostTracker
    rows: dict[str, str] = {}
    acc = CostTracker(pricing=tracker.pricing)
    win = getattr(getattr(ctx.components, "compaction", None), "max_tokens", None)
    mm = bool((ctx.loop.capabilities or {}).get("modalities"))
    for event_id, rec in records.items():
        u = rec.get("total")
        if u is None:
            continue
        # 每轮窗口优先用记录快照；显式 0/None = 未知，不显示；只有旧记录
        # 缺字段时才回退当前窗口。上下文 input 复用 last/step_usages，
        # 绝不能用本轮 total。
        if "context_window" in rec:
            _cw = rec.get("context_window")
            row_win = _cw if isinstance(_cw, int) and _cw > 0 else None
        else:
            row_win = win
        last_single = rec.get("last")
        if last_single is None:
            steps = rec.get("step_usages")
            if isinstance(steps, list) and steps:
                last_single = steps[-1]
        acc.add(u, last_call=u)
        rows[str(event_id)] = acc.format_summary(
            context_window=row_win, multimodal=mm, last_call=u,
            last_single=last_single)
    return rows


def _replay_history(ctx: CommandContext, *, title: str = "当前对话") -> None:
    """重放渲染统一 helper（2026-08-17 渲染收敛——resume/revert/revert undo）。

    T4（2026-10-31）：**从事件重投影**渲染——不再接收消息条数（第二坐标已删）。
    revert 已由 RevertEvent 生效 ⇒ 投影天然只含当前分支；调用方无需截断。

    Args:
        ctx: 命令上下文（`ctx.context.events` 为唯一真源）
        title: 分隔标题（默认"当前对话"；resume 用"已恢复的对话"）
    """
    from deeparche.orch.transcript import DisplayProjector
    from deeparche.product.orch.transcript_view import (
        filter_display_messages, to_messages)

    ctx.emit(f"  ── {title} ──", L_DIM)
    # 只投影当前 ContextWindow（显式 UNBOUNDED）；不读 journal/loaded 全量。
    msgs = to_messages(DisplayProjector.project(current_events(ctx)))
    # 产品展示投影：命令 input/output 按 [display.commands] 过滤
    # （live 当前输出始终显示，不受本策略限制）。
    msgs = filter_display_messages(
        msgs, getattr(ctx, "command_visibility", None))
    # 2026-08-17（用户语义纠正——每轮都要 cost）：预计算逐轮 cost 行随
    # 渲染传入——展示层渲染每轮内容后紧跟该轮 cost 行（而非集中堆末尾）。
    # 旧签名单参回调（TUI/示例）兼容：inspect 判定——仅双参回调接收行
    import inspect
    rows = _cost_rows(ctx, msgs)
    try:
        n_params = len(inspect.signature(ctx.render_history).parameters)
    except (TypeError, ValueError):
        n_params = 1
    if n_params >= 2:
        ctx.render_history(msgs, rows)
    else:
        ctx.render_history(msgs)
