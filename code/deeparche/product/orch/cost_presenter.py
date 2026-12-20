"""公共成本 presenter（逐轮/逐 step 文本单源；只格式化，不做计费计算）。"""

from __future__ import annotations

import copy
from typing import Any

COST_UNVERIFIED = "  [成本] UNVERIFIED（无法映射到账本事件；未猜测）"


def assistant_cost_event_ids(msgs: list[dict]) -> list[str]:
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


def _event_fields(raw: Any) -> tuple[str, str, Any, str]:
    if isinstance(raw, dict):
        return (str(raw.get("event_id") or ""), str(raw.get("kind") or ""),
                raw.get("payload"), str(raw.get("seq") or 0))
    return (str(getattr(raw, "event_id", "") or ""),
            str(getattr(raw, "kind", "") or ""),
            getattr(raw, "payload", None),
            str(getattr(raw, "seq", 0) or 0))


def event_window_meta(context: Any) -> dict[str, dict]:
    out: dict[str, dict] = {}
    events = getattr(context, "events", ()) or ()
    for ev in events:
        eid, kind, payload, _seq = _event_fields(ev)
        if kind != "turn" or not hasattr(payload, "get"):
            continue
        turn = payload.get("turn") or {}
        if not hasattr(turn, "get") or turn.get("role") != "assistant":
            continue
        if eid:
            out[eid] = payload
    return out


def event_turn_elapsed(context: Any) -> dict[str, float]:
    elapsed: dict[str, float] = {}
    meta_ms: dict[str, float] = {}
    events = getattr(context, "events", ()) or ()
    for ev in events:
        eid, kind, payload, _seq = _event_fields(ev)
        if not hasattr(payload, "get"):
            continue
        if kind == "turn":
            turn = payload.get("turn") or {}
            if not hasattr(turn, "get") or turn.get("role") != "assistant":
                continue
            usage = payload.get("usage")
            if not eid or not hasattr(usage, "get"):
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


def turn_display_cost(turn: Any) -> float | None:
    totals = turn.total_by_unit
    if len(totals) == 1:
        return float(next(iter(totals.values())))
    if not totals and turn.unpriced_entries:
        return 0.0
    return None


def present_turn_cost_info(info: Any) -> str:
    usage = getattr(info, "usage", None)
    if info is not None and hasattr(usage, "input_tokens"):
        in_tok = int(getattr(usage, "input_tokens", 0) or 0)
        out_tok = int(getattr(usage, "output_tokens", 0) or 0)
        cache_read = int(getattr(usage, "cache_read_tokens", 0) or 0)
        cache_miss = int(getattr(usage, "cache_miss_tokens", 0) or 0)
        calls = int(getattr(usage, "calls", 0) or 0)
    else:
        in_tok = out_tok = cache_read = cache_miss = calls = 0
    step_id = str(getattr(info, "step_id", "") or "")
    turn_id = str(getattr(info, "turn_id", "") or "")
    event_id = str(getattr(info, "event_id", "") or "")
    if step_id:
        head = f"step {step_id}"
    else:
        head = f"turn {turn_id or event_id or '-'}"
    bits = [head]
    state = str(getattr(info, "state", "") or "")
    if state:
        bits.append(state)
    bits.append(f"in {in_tok} out {out_tok}")
    if cache_read or cache_miss:
        bits.append(f"cache {cache_read}/{cache_miss}")
    if calls:
        bits.append(f"calls {calls}")
    totals = getattr(info, "totals_by_unit", None) or {}
    if totals:
        bits.append("cost " + ", ".join(
            f"{unit} {amount}" for unit, amount in sorted(totals.items())))
    else:
        total = getattr(info, "total", None)
        amount = getattr(total, "amount", None) if total is not None else None
        unit = str(getattr(total, "unit", "") or "") if total is not None else ""
        if amount is not None:
            bits.append(f"cost {unit} {amount}".strip())
        elif bool(getattr(info, "unpriced", False)):
            bits.append("unpriced")
    step_count = int(getattr(info, "step_count", 0) or 0)
    if step_count and not step_id:
        bits.append(f"steps {step_count}")
    return " · ".join(bits)


def present_turn_cost_rows(
    tracker: Any,
    *,
    visible_event_ids: list[str] | None = None,
    records: dict | None = None,
    context_window: int | None = None,
    multimodal: bool = False,
    event_meta: dict[str, dict] | None = None,
    event_elapsed: dict[str, float] | None = None,
    restrict_to_visible: bool = True,
) -> dict[str, str]:
    from deeparche.core.types import Usage
    from deeparche.llm.pricing import CostTracker, TurnCost

    if tracker is None:
        return {}
    turns = [t for t in (getattr(tracker, "structured_turns", ()) or ())
             if isinstance(t, TurnCost)]
    visible = list(visible_event_ids or [])
    if not turns:
        return {eid: COST_UNVERIFIED
                for eid in visible} if restrict_to_visible else {}
    records = records if isinstance(records, dict) else {}
    event_meta = event_meta if isinstance(event_meta, dict) else {}
    event_elapsed = event_elapsed if isinstance(event_elapsed, dict) else {}
    win = context_window

    mapped: dict[int, str] = {}
    used: set[str] = set()
    for i, turn in enumerate(turns):
        eid = next((str(e.event_id) for e in turn.entries if e.event_id), "")
        if eid and eid not in used:
            mapped[i] = eid
            used.add(eid)
    render_ids = set(visible) if (restrict_to_visible and visible) else None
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
        cost = turn_display_cost(turn)
        at = min((e.pricing.captured_at for e in turn.entries
                  if e.pricing.captured_at), default=0.0)
        tier = next((e.pricing.tier for e in turn.entries
                     if e.pricing.tier is not None), None)
        acc.total.add(usage)
        acc.per_turn.append(copy.copy(usage))
        acc.turn_usage = usage if cost is not None else None
        if cost is not None:
            acc.turn_costs.append({"at": float(at), "cost": cost,
                                   "tier": tier})
        if not eid:
            continue
        if not turn.entries:
            if render_ids is None or eid in render_ids:
                rows[eid] = COST_UNVERIFIED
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
            context_window=row_win, multimodal=multimodal, last_call=usage,
            last_single=last_single)
    if restrict_to_visible:
        _mapped_ids = set(mapped.values())
        for _eid in visible:
            if _eid not in _mapped_ids:
                rows[_eid] = COST_UNVERIFIED
    return rows


__all__ = [
    "COST_UNVERIFIED",
    "assistant_cost_event_ids",
    "event_turn_elapsed",
    "event_window_meta",
    "present_turn_cost_info",
    "present_turn_cost_rows",
    "turn_display_cost",
]
