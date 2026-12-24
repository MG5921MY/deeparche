"""公共成本 DTO 转换（内部 CostTracker/SessionCostReport/StepCost → 冻结 DTO）。"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

from deeparche.core.types import Usage
from deeparche.product.api.display import (
    CostComponentInfo,
    CostReportInfo,
    MoneyInfo,
    PricingInfo,
    TurnCostInfo,
    UsageInfo,
)
from deeparche.product.orch.cost_presenter import present_turn_cost_info

if TYPE_CHECKING:
    from deeparche.product.harness.page import CostPageMeta, PageResult

REPORT_TURN_ROWS_LIMIT = 50


def usage_info(usage: Any) -> UsageInfo:
    if isinstance(usage, UsageInfo):
        return usage
    if usage is None:
        return UsageInfo()
    return UsageInfo(
        input_tokens=int(getattr(usage, "input_tokens", 0) or 0),
        output_tokens=int(getattr(usage, "output_tokens", 0) or 0),
        reasoning_tokens=int(getattr(usage, "reasoning_tokens", 0) or 0),
        cache_read_tokens=int(getattr(usage, "cache_read_tokens", 0) or 0),
        cache_miss_tokens=int(getattr(usage, "cache_miss_tokens", 0) or 0),
        cache_write_tokens=int(getattr(usage, "cache_write_tokens", 0) or 0),
        image_tokens=int(getattr(usage, "image_tokens", 0) or 0),
        audio_tokens=int(getattr(usage, "audio_tokens", 0) or 0),
        video_tokens=int(getattr(usage, "video_tokens", 0) or 0),
        estimated=bool(getattr(usage, "estimated", False)),
        elapsed=float(getattr(usage, "elapsed", 0.0) or 0.0),
        calls=int(getattr(usage, "calls", 0) or 0),
    )


def money_info(money: Any, *, priced: bool | None = None) -> MoneyInfo | None:
    if money is None:
        return None
    amount = getattr(money, "amount", None)
    if amount is None:
        return MoneyInfo(amount=None, unit=str(getattr(money, "unit", "") or ""),
                         priced=bool(priced) if priced is not None else False)
    unit = str(getattr(money, "unit", "") or "")
    is_priced = bool(unit) if priced is None else bool(priced)
    return MoneyInfo(amount=format(amount, "f"), unit=unit, priced=is_priced)


def component_info(component: Any) -> CostComponentInfo:
    return CostComponentInfo(
        kind=str(getattr(component, "kind", "") or ""),
        tokens=int(getattr(component, "tokens", 0) or 0),
        rate_per_million=(
            format(component.rate_per_million, "f")
            if getattr(component, "rate_per_million", None) is not None
            else None),
        amount=money_info(getattr(component, "amount", None)),
    )


def pricing_info(snapshot: Any) -> PricingInfo | None:
    if snapshot is None:
        return None
    rates_raw = getattr(snapshot, "rates", None) or {}
    rates = {str(k): format(v, "f") for k, v in rates_raw.items()}
    tier = getattr(snapshot, "tier", None)
    return PricingInfo(
        provider=str(getattr(snapshot, "provider", "") or ""),
        model=str(getattr(snapshot, "model", "") or ""),
        source=str(getattr(snapshot, "source", "") or ""),
        unit=str(getattr(snapshot, "unit", "") or ""),
        rates=rates,
        tier=(int(tier) if tier is not None else None),
        captured_at=float(getattr(snapshot, "captured_at", 0.0) or 0.0),
        reported=bool(getattr(snapshot, "reported", False)),
    )


def _entry_step_id(entry: Any) -> str:
    event_id = str(getattr(entry, "event_id", "") or "")
    step_index = getattr(entry, "step_index", None)
    if event_id and step_index is not None:
        return f"{event_id}:{step_index}"
    return str(getattr(entry, "entry_id", "") or "")


def turn_info_from_turn_cost(turn: Any, *, text: str = "") -> TurnCostInfo:
    from dataclasses import replace

    entries = tuple(getattr(turn, "entries", ()) or ())
    usage = Usage()
    for entry in entries:
        usage.add(entry.usage)
    bound_event_id = next(
        (str(e.event_id) for e in entries if getattr(e, "event_id", None)), "")
    step_ids = tuple(_entry_step_id(e) for e in entries)
    totals = {
        str(unit): format(amount, "f")
        for unit, amount in (getattr(turn, "total_by_unit", {}) or {}).items()
    }
    owner = str(getattr(entries[0], "owner", "main") if entries else "main")
    info = TurnCostInfo(
        turn_id=str(getattr(turn, "turn_id", "") or "") or None,
        event_id=bound_event_id or None,
        owner=owner,
        usage=usage_info(usage),
        step_ids=step_ids,
        totals_by_unit=totals,
        partial=bool(getattr(turn, "partial", False)),
        unpriced=bool(int(getattr(turn, "unpriced_entries", 0) or 0)),
        diagnostics=tuple(dict(d) for d in
                          (getattr(turn, "diagnostics", ()) or ())),
        text=text,
    )
    if info.text:
        return info
    return replace(info, text=present_turn_cost_info(info))


def turn_info_from_step(step: Any) -> TurnCostInfo:
    from dataclasses import replace

    total = money_info(getattr(step, "total", None),
                       priced=bool(getattr(step, "priced", False)))
    totals: dict[str, str] = {}
    raw_total = getattr(step, "total", None)
    if raw_total is not None and getattr(raw_total, "amount", None) is not None:
        totals[str(getattr(raw_total, "unit", "") or "")] = format(
            raw_total.amount, "f")
    info = TurnCostInfo(
        turn_id=getattr(step, "turn_id", None),
        event_id=str(getattr(step, "assistant_event_id", "") or "") or None,
        step_id=str(getattr(step, "step_id", "") or "") or None,
        step_index=getattr(step, "step_index", None),
        owner=str(getattr(step, "owner", "main") or "main"),
        state=str(getattr(step, "state", "") or ""),
        usage=usage_info(getattr(step, "usage", None)),
        step_ids=(str(getattr(step, "step_id", "") or ""),)
        if getattr(step, "step_id", None) else (),
        totals_by_unit=totals,
        pricing_snapshot=pricing_info(getattr(step, "pricing_snapshot", None)),
        components=tuple(component_info(c) for c in
                         (getattr(step, "components", ()) or ())),
        total=total,
        priced=bool(getattr(step, "priced", False)),
        unpriced=bool(getattr(step, "unpriced", False)),
        partial=str(getattr(step, "state", "") or "") == "partial",
        text="",
    )
    return replace(info, text=present_turn_cost_info(info))


def steps_page_from_view(
        view: Any) -> "PageResult[TurnCostInfo, CostPageMeta]":
    """内部 step 视图 → `PageResult[TurnCostInfo, CostPageMeta]`（entity 页）。

    页元数据保留 schema/session/owner/source/diagnostics/partial；
    `next_cursor` 只在 has_more 时给出（keyset = next_before_step_id）。
    """
    from deeparche.product.harness.page import (
        CostPageMeta, PageCursor, PageResult)

    steps = tuple(turn_info_from_step(step)
                  for step in (getattr(view, "steps", ()) or ()))
    partial = getattr(view, "partial", None)
    next_before = getattr(view, "next_before_step_id", None)
    has_more = bool(getattr(view, "has_more", False))
    next_cursor = (
        PageCursor(kind="keyset", value=str(next_before), direction="backward")
        if has_more and next_before else None)
    return PageResult(
        items=steps,
        page=CostPageMeta(
            kind="entity",
            has_more=has_more,
            next_cursor=next_cursor,
            schema=int(getattr(view, "schema", 1) or 1),
            session_id=str(getattr(view, "session_id", "") or ""),
            owner=str(getattr(view, "owner", "main") or "main"),
            source=str(getattr(view, "source", "history") or "history"),
            diagnostics=tuple(dict(d) for d in
                              (getattr(view, "diagnostics", ()) or ())),
            partial=dict(partial) if partial is not None else None,
        ),
    )


def slice_turn_costs(turns: list[Any], *, limit: int,
                     before_turn_id: str | None = None
                     ) -> tuple[list[Any], str | None, bool, dict | None]:
    if before_turn_id is not None:
        target = str(before_turn_id)
        idx = next((i for i, turn in enumerate(turns)
                    if str(getattr(turn, "turn_id", "") or "") == target),
                   None)
        if idx is None:
            return [], None, False, {
                "kind": "before_turn_id_unknown",
                "before_turn_id": target,
                "message": "分页游标不在当前账本 turns 中——返回空页",
            }
        candidates = turns[:idx]
    else:
        candidates = turns
    start = max(0, len(candidates) - int(limit))
    has_more = start > 0
    page_turns = list(candidates[start:])
    next_before = (
        str(getattr(page_turns[0], "turn_id", "") or "")
        if has_more and page_turns else None)
    return page_turns, next_before, has_more, None


def turns_page_from_turn_costs(
    turns: list[Any], *, session_id: str, owner: str, limit: int,
    before_turn_id: str | None = None, texts: dict[str, str] | None = None,
    diagnostics: tuple[dict, ...] = (),
) -> "PageResult[TurnCostInfo, CostPageMeta]":
    """派生账本 turn 列表 → `PageResult[TurnCostInfo, CostPageMeta]`。"""
    from deeparche.product.harness.page import (
        CostPageMeta, PageCursor, PageResult)

    page_turns, next_before, has_more, cursor_diag = slice_turn_costs(
        turns, limit=limit, before_turn_id=before_turn_id)
    texts = texts if isinstance(texts, dict) else {}
    rows = []
    for turn in page_turns:
        event_id = next((str(e.event_id) for e in
                         (getattr(turn, "entries", ()) or ())
                         if getattr(e, "event_id", None)), "")
        text = texts.get(event_id, "") if event_id else ""
        rows.append(turn_info_from_turn_cost(turn, text=text))
    diags = list(diagnostics)
    if cursor_diag is not None:
        diags.append(cursor_diag)
    next_cursor = (
        PageCursor(kind="keyset", value=str(next_before), direction="backward")
        if has_more and next_before else None)
    return PageResult(
        items=tuple(rows),
        page=CostPageMeta(
            kind="entity",
            has_more=bool(has_more),
            next_cursor=next_cursor,
            schema=None,
            session_id=session_id,
            owner=owner,
            source="derived",
            diagnostics=tuple(diags),
            partial=None,
        ),
    )


def report_from_session_report(
    report: Any,
    *,
    session_id: str,
    source: str,
    verified: bool,
    extra_diagnostics: tuple[dict, ...] = (),
    partial_extra: bool = False,
    include_turn_rows: bool = False,
    turn_texts: dict[str, str] | None = None,
    turns_for_rows: list[Any] | None = None,
) -> CostReportInfo:
    totals = {
        str(unit): format(money.amount, "f")
        for unit, money in (report.totals_by_unit or {}).items()
        if money.amount is not None
    }
    by_owner = {
        str(owner): {str(unit): format(amount, "f")
                     for unit, amount in units.items()}
        for owner, units in (report.by_owner or {}).items()
    }
    usage = Usage()
    for entry in (report.entries or ()):
        usage.add(entry.usage)
    diagnostics = tuple(dict(d) for d in (report.diagnostics or ())) + tuple(
        dict(d) for d in extra_diagnostics)
    rows: tuple[TurnCostInfo, ...] = ()
    rows_has_more = False
    rows_next = None
    if include_turn_rows:
        source_turns = (list(turns_for_rows) if turns_for_rows is not None
                        else list(report.turn_costs or ()))
        page_turns, rows_next, rows_has_more, _cursor_diag = slice_turn_costs(
            source_turns, limit=REPORT_TURN_ROWS_LIMIT)
        texts = turn_texts if isinstance(turn_texts, dict) else {}
        built = []
        for turn in page_turns:
            event_id = next((str(e.event_id) for e in
                             (getattr(turn, "entries", ()) or ())
                             if getattr(e, "event_id", None)), "")
            built.append(turn_info_from_turn_cost(
                turn, text=texts.get(event_id, "") if event_id else ""))
        rows = tuple(built)
    return CostReportInfo(
        schema=1,
        session_id=session_id,
        source=source,
        verified=bool(verified),
        as_of=float(time.time()),
        usage=usage_info(usage),
        totals_by_unit=totals,
        by_owner=by_owner,
        unpriced_usage=dict(report.unpriced_usage or {}),
        mixed_currency=bool(report.mixed_currency),
        partial=bool(report.partial or partial_extra),
        diagnostics=diagnostics,
        turn_count=len(report.turn_costs or ()),
        turn_rows=rows,
        turn_rows_has_more=bool(rows_has_more),
        turn_rows_next_before_turn_id=rows_next,
    )


def ledger_diagnostics(tracker: Any, context: Any) -> list[dict]:
    diags: list[dict] = []
    if tracker is not None:
        diags.extend(dict(d) for d in
                     (getattr(tracker, "ledger_diagnostics", ()) or ()))
        turns = list(getattr(tracker, "structured_turns", ()) or ())
        per_turn = list(getattr(tracker, "per_turn", ()) or ())
        if len(turns) != len(per_turn) and not any(
                d.get("kind") == "cost_ledger_inconsistent" for d in diags):
            diags.append({
                "kind": "cost_ledger_inconsistent",
                "message": "per_turn 与 structured.turn_costs 轮数不一致",
                "per_turn": len(per_turn),
                "structured_turns": len(turns),
            })
        unbound = sum(
            1 for turn in turns
            if getattr(turn, "entries", None) and not any(
                getattr(entry, "event_id", None)
                for entry in turn.entries))
        if unbound:
            diags.append({
                "kind": "cost_ledger_unbound_turns",
                "message": "派生账本含未绑定事件的私有轮次——无法按事件校验",
                "unbound_turns": int(unbound),
            })
    else:
        turns = []
    if not turns:
        events = getattr(context, "events", ()) or ()
        for ev in events:
            raw = ev.to_dict() if hasattr(ev, "to_dict") else ev
            if not isinstance(raw, dict) or raw.get("kind") != "turn":
                continue
            payload = raw.get("payload") or {}
            turn = payload.get("turn") or {}
            if not isinstance(turn, dict) or turn.get("role") != "assistant":
                continue
            if isinstance(payload.get("usage"), dict):
                diags.append({
                    "kind": "cost_ledger_missing",
                    "message": "派生成本账本缺失（默认不重放事件；可显式 verify=True）",
                })
                break
    return diags


__all__ = [
    "REPORT_TURN_ROWS_LIMIT",
    "component_info",
    "ledger_diagnostics",
    "money_info",
    "pricing_info",
    "report_from_session_report",
    "slice_turn_costs",
    "steps_page_from_view",
    "turn_info_from_step",
    "turn_info_from_turn_cost",
    "turns_page_from_turn_costs",
    "usage_info",
]
