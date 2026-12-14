"""命令辅助——时间格式化 / 消息规范化 / 成本与历史行。

S3 2026-09-12 自 actions.py 拆分；供会话/智能体/回滚各命令域复用。
"""

from __future__ import annotations

import copy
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


def emit_session_ref_error(ctx: CommandContext, resolution, *,
                           action: str = "选择会话") -> None:
    """渲染会话引用解析失败（匹配语义在 `session_service.match_session_ref`）。

    完整 id 之外的引用不自动择一：列出 `名称 | id | last_active` 候选并
    提示改用完整 id；未命中则明确“会话不存在”。渲染留在命令层（服务
    只返回状态与候选，不依赖展示）。
    """
    ref = str(getattr(resolution, "ref", "") or "")
    error = str(getattr(resolution, "error", "") or "")
    if error == "not_found":
        ctx.emit(f"  未找到会话: {ref}（会话不存在；用 /sessions list 查看 id）",
                 L_ERR)
        return
    matches = tuple(getattr(resolution, "matches", ()) or ())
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
    from deeparche.product.orch.session_service import match_session_ref

    resolution = match_session_ref(
        sessions, ref, allow_missing=allow_missing)
    if resolution.error:
        emit_session_ref_error(ctx, resolution, action=action)
        return "", resolution.error
    return resolution.session_id, ""


def __getattr__(name: str) -> object:
    """模块级懒再导出（2026-09-14）：`_normalize_messages` 已迁至
    `product/orch/restore.normalize_messages`（三入口单源）——旧私有名
    保持可用（PEP 562，避免 helpers 导入面变重）。"""
    if name == "_normalize_messages":
        from deeparche.product.orch.restore import normalize_messages
        return normalize_messages
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

_COST_UNVERIFIED = (
    "  [成本] UNVERIFIED（无法映射到账本事件；未猜测）")


def _assistant_cost_event_ids(msgs: list[dict]) -> list[str]:
    """可见 assistant 终止事件 id（有序；带 tool_calls 的中间轮不记成本行）。"""
    out: list[str] = []
    for msg in msgs or ():
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            continue
        if msg.get("tool_calls"):
            continue
        eid = str(msg.get("event_id") or msg.get("id") or "")
        if eid:
            out.append(eid)
    return out


def _event_window_meta(context: Any) -> dict[str, dict]:
    """event_id → assistant payload（仅展示窗口快照；不是会计来源）。"""
    out: dict[str, dict] = {}
    events = getattr(context, "events", ()) or ()
    for ev in events:
        raw = ev.to_dict() if hasattr(ev, "to_dict") else ev
        if not isinstance(raw, dict) or raw.get("kind") != "turn":
            continue
        payload = raw.get("payload") or {}
        turn = payload.get("turn") or {}
        if turn.get("role") != "assistant":
            continue
        eid = str(raw.get("event_id") or "")
        if eid:
            out[eid] = payload
    return out


def _event_turn_elapsed(context: Any) -> dict[str, float]:
    """event_id → durable turn 生成耗时（秒；仅展示重建）。

    TG2（PLAN-000423）：assistant payload.usage.elapsed 优先；缺失时回退
    sys_turn_meta.generation_ms（target_event_id）。只认 >0 的记录——
    缺失/0 = 未记录，不拿 duration_ms（wall）冒充，也不累加 step elapsed。
    """
    elapsed: dict[str, float] = {}
    meta_ms: dict[str, float] = {}
    events = getattr(context, "events", ()) or ()
    for ev in events:
        raw = ev.to_dict() if hasattr(ev, "to_dict") else ev
        if not isinstance(raw, dict):
            continue
        kind = raw.get("kind")
        payload = raw.get("payload")
        if not isinstance(payload, dict):
            continue
        if kind == "turn":
            turn = payload.get("turn") or {}
            if not isinstance(turn, dict) or turn.get("role") != "assistant":
                continue
            eid = str(raw.get("event_id") or "")
            usage = payload.get("usage")
            if not eid or not isinstance(usage, dict):
                continue
            value = usage.get("elapsed")
            if isinstance(value, (int, float)) and float(value) > 0:
                elapsed[eid] = float(value)
        elif kind == "sys_turn_meta":
            target = str(payload.get("target_event_id") or "")
            value = payload.get("generation_ms")
            if target and isinstance(value, (int, float)) and float(value) > 0:
                meta_ms[target] = float(value) / 1000.0
    for eid, seconds in meta_ms.items():
        elapsed.setdefault(eid, seconds)
    return elapsed


def _turn_display_cost(turn: Any) -> float | None:
    """TurnCost → 历史行金额（记录时快照；不按当前 pricing 重算）。

    多单位/无法表示的 turn 返回 None（显示“未记录”，不隐式合并）。
    """
    totals = turn.total_by_unit
    if len(totals) == 1:
        return float(next(iter(totals.values())))
    if not totals and turn.unpriced_entries:
        return 0.0
    return None


def _cost_rows(ctx: CommandContext, msgs: list[dict]) -> dict[str, str]:
    """从完整 CostLedger 重放历史逐轮成本行（T2 2026-12-10）。

    会计来源 = `cost_tracker.structured_turns`（完整物化投影，含窗口外历史）；
    `usage_records()` 只作**窗口/last/estimated 展示辅助**；turn 生成耗时
    只从 durable 事件重建（assistant usage.elapsed 或 sys_turn_meta
    .generation_ms，TG2/PLAN-000423），不依赖 usage 窗口。行按 assistant
    终止事件 event_id 映射；旧记录 event_id=None 时按可见 assistant 有序
    后缀映射，无法映射则不猜。旧事件 elapsed=0 保持未记录，不拿
    duration_ms 冒充。
    """
    tracker = ctx.cost_tracker
    context = getattr(ctx, "context", None)
    if tracker is None:
        return {}
    from deeparche.core.types import Usage
    from deeparche.llm.pricing import CostTracker, TurnCost
    turns = [t for t in (getattr(tracker, "structured_turns", ()) or ())
             if isinstance(t, TurnCost)]
    visible = _assistant_cost_event_ids(msgs)
    if not turns:
        # 账本缺失但仍有可见 assistant：显式 UNVERIFIED，不静默无行。
        return {eid: _COST_UNVERIFIED for eid in visible}
    records = (context.usage_records()
               if context is not None
               and callable(getattr(context, "usage_records", None)) else {})
    win = getattr(getattr(ctx.components, "compaction", None), "max_tokens", None)
    mm = bool((ctx.loop.capabilities or {}).get("modalities"))
    event_meta = _event_window_meta(context)
    event_elapsed = _event_turn_elapsed(context)

    # 1) 直接映射：新记录已有真实 event_id。
    mapped: dict[int, str] = {}
    used: set[str] = set()
    for i, turn in enumerate(turns):
        eid = next((str(e.event_id) for e in turn.entries if e.event_id), "")
        if eid and eid not in used:
            mapped[i] = eid
            used.add(eid)
    # 2) 旧记录（event_id=None）：完整 ledger 与可见 assistant 的有序后缀
    #    一一对应；多出的旧轮次保留在累计里但不伪造事件映射。
    render_ids = set(visible) if visible else None
    free = [eid for eid in visible if eid not in used]
    unbound = [i for i in range(len(turns)) if i not in mapped]
    n = min(len(unbound), len(free))
    for j in range(n):
        mapped[unbound[-n + j]] = free[-n + j]

    acc = CostTracker(pricing=tracker.pricing)
    rows: dict[str, str] = {}

    def _as_usage(value: Any) -> Any:
        if isinstance(value, dict):
            return Usage.from_dict(value)
        return value

    for i, turn in enumerate(turns):
        usage = Usage()
        for entry in turn.entries:
            usage.add(entry.usage)
        last_single = turn.entries[-1].usage if turn.entries else None
        eid = mapped.get(i, "")
        rec = records.get(eid) if eid else None
        # TG2（PLAN-000423）：生成耗时是 durable turn 事实——只从事件重建；
        # 不取窗口 usage 的 elapsed、不累加 step elapsed（Usage.add 本就不加）。
        if eid:
            _elapsed = event_elapsed.get(eid, 0.0)
            if _elapsed > 0:
                usage.elapsed = _elapsed
        if rec:
            rec_total = _as_usage(rec.get("total"))
            usage.estimated = bool(
                usage.estimated or getattr(rec_total, "estimated", False))
            if rec.get("last") is not None:
                last_single = _as_usage(rec["last"])
            else:
                steps = rec.get("step_usages")
                last_single = (_as_usage(steps[-1])
                               if isinstance(steps, list) and steps else None)
        cost = _turn_display_cost(turn)
        at = min((e.pricing.captured_at for e in turn.entries
                  if e.pricing.captured_at), default=0.0)
        tier = next((e.pricing.tier for e in turn.entries
                     if e.pricing.tier is not None), None)
        acc.total.add(usage)
        acc.per_turn.append(copy.copy(usage))
        # turn_usage 只在金额可表示时设置——format_summary 的“本轮费用”
        # 依据 last_turn_cost；多单位不拿上一轮金额冒充本轮。
        acc.turn_usage = usage if cost is not None else None
        if cost is not None:
            acc.turn_costs.append({"at": float(at), "cost": cost,
                                   "tier": tier})
        if not eid:
            continue
        if not turn.entries:
            if render_ids is None or eid in render_ids:
                rows[eid] = _COST_UNVERIFIED
            continue
        if render_ids is not None and eid not in render_ids:
            continue
        if rec is not None:
            if "context_window" in rec:
                _cw = rec.get("context_window")
                row_win = (_cw if isinstance(_cw, int) and _cw > 0
                           else None)
            else:
                row_win = win
        else:
            meta = event_meta.get(eid) or {}
            if "context_window" in meta:
                _cw = meta.get("context_window")
                row_win = (_cw if isinstance(_cw, int) and _cw > 0
                           else None)
            else:
                row_win = win
        rows[eid] = acc.format_summary(
            context_window=row_win, multimodal=mm, last_call=usage,
            last_single=last_single)
    # 可见 assistant 没有对应账本记录（缓存截断/事件缺失）⇒ UNVERIFIED，
    # 不静默省略、不借用相邻轮金额。
    _mapped_ids = set(mapped.values())
    for _eid in visible:
        if _eid not in _mapped_ids:
            rows[_eid] = _COST_UNVERIFIED
    return rows


def _replay_history(ctx: CommandContext, *, title: str = "当前对话") -> None:
    """重放渲染统一 helper（2026-08-17 渲染收敛——resume/revert/revert undo）。

    T4（2026-10-31）：**从事件重投影**渲染——不再接收消息条数（第二坐标已删）。
    revert 已由 RevertEvent 生效 ⇒ 投影天然只含当前分支；调用方无需截断。

    Args:
        ctx: 命令上下文（`ctx.context.events` 为唯一真源）
        title: 分隔标题（默认"当前对话"；resume 用"已恢复的对话"）
    """
    from deeparche.core.tool_timing import project_tool_timings
    from deeparche.orch.transcript import DisplayProjector
    from deeparche.product.orch.transcript_view import (
        filter_display_messages, to_messages)

    ctx.emit(f"  ── {title} ──", L_DIM)
    # 只投影当前 ContextWindow（显式 UNBOUNDED）；不读 journal/loaded 全量。
    tool_timings = {
        t.call_id: t.duration_ms
        for t in project_tool_timings(list(current_events(ctx)))
    }
    msgs = to_messages(
        DisplayProjector.project(current_events(ctx)),
        tool_timings=tool_timings)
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
