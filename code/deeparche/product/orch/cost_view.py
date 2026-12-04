"""父成本只读派生视图（M1.1b 2026-10-23）。

事实源：
- 父自身成本 = 父 `cost_data`（assistant usage 投影）；
- 子成本 = 父事件流里的 **`sys_subagent_result`** 摘要（子 scope id +
  usage/cost）；不读子事件内容流，不写父 ledger。

视图只读；缺失/异常的子成本标 `partial/unknown`，不伪造 0。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Iterable


def _payload(ev: Any) -> dict:
    if hasattr(ev, "payload"):
        return dict(ev.payload or {})
    return dict((ev or {}).get("payload") or {})


def _kind(ev: Any) -> str:
    if hasattr(ev, "kind"):
        return str(ev.kind)
    if isinstance(ev, dict):
        return str(ev.get("kind") or "")
    return ""

def _tokens(usage: Any) -> int:
    if not isinstance(usage, Mapping):
        return 0
    return sum(int(usage.get(k) or 0) for k in (
        "input_tokens", "output_tokens", "reasoning_tokens",
        "cache_read_tokens", "cache_write_tokens"))


def _cost_parts(cost: Any, *, empty_is_known: bool = False
                ) -> tuple[dict[str, float], bool, bool]:
    """返回 (unit_costs, partial, unknown)。

    structured 缺失/损坏 = unknown；多 unit = unknown（不隐式换算）；
    只解析单 unit 的 total_by_unit。own 的空 structured 是已知空，
    child 的空 structured 仍按缺失处理。
    """
    if not isinstance(cost, Mapping):
        return {}, True, True
    structured = cost.get("structured")
    if not isinstance(structured, Mapping):
        return {}, True, True
    turns = structured.get("turn_costs")
    if not isinstance(turns, (list, tuple)):
        return {}, True, True
    if not turns:
        return ({}, False, False) if empty_is_known else ({}, True, True)
    units: dict[str, float] = {}
    bad = False
    for turn in turns:
        if not isinstance(turn, Mapping):
            bad = True
            continue
        totals = turn.get("total_by_unit")
        if not isinstance(totals, Mapping):
            bad = True
            continue
        for unit, amount in totals.items():
            name = str(unit or "")
            if not name:
                bad = True
                continue
            try:
                value = float(amount)
            except (TypeError, ValueError):
                bad = True
                continue
            if value < 0:
                bad = True
                continue
            units[name] = units.get(name, 0.0) + value
    if bad or not units:
        return units, True, True
    if len(units) > 1:
        return units, True, True
    return units, False, False


def _cost_total(cost: Any) -> float | None:
    """单 unit 已知金额；legacy/多 unit/损坏 = None（不伪造 0）。"""
    units, _partial, _unknown = _cost_parts(cost)
    if len(units) != 1:
        return None
    return next(iter(units.values()))


def derive_parent_cost(cost_data: dict | None,
                       events: Iterable[Any] | None) -> dict:
    """父成本 = 自身 + 各子结果摘要；只读、可重放、不双记。

    Returns:
        {
          "own": {"usage": {...}, "cost": float|None,
                  "unit_costs": {...}, "partial": bool, "unknown": bool},
          "children": [{child_scope_id, session_id, usage, cost,
                        unit_costs, status, partial, unknown}],
          "child_scope_ids": [...],
          "total": {"usage": {...}, "cost": float|None, "unit_costs": {...}},
          "partial": bool,   # 有 child/自身缺 usage/cost 或未知单价
          "unknown": bool,   # 旧/无 structured、多 unit、异常 child
        }
    """
    own_data = cost_data or {}
    own_usage = dict(own_data.get("total") or {})
    own_units, own_partial, own_unknown = _cost_parts(
        own_data, empty_is_known=True)
    if not own_units and not own_partial and not own_unknown:
        own_cost = 0.0
    else:
        own_cost = (next(iter(own_units.values()))
                    if len(own_units) == 1 else None)
    # 按子身份去重：同一 child 的重复/重试结果只保留**最后一条**；
    # 首次出现决定顺序。key 优先级 child_scope_id → subagent_id → session_id，
    # 全缺时用事件 id/序号兜底（匿名结果不互相合并）。
    ordered: dict[str, dict] = {}
    for idx, ev in enumerate(events or ()):
        if _kind(ev) != "sys_subagent_result":
            continue
        p = _payload(ev)
        usage = p.get("usage")
        cost = p.get("cost")
        status = str(p.get("status") or "")
        scope_id = str(p.get("child_scope_id") or "")
        subagent_id = str(p.get("subagent_id") or "")
        session_id = str(p.get("session_id") or "")
        key = (scope_id or subagent_id or session_id
               or str(getattr(ev, "event_id", "") or f"__anon__:{idx}"))
        units, cost_partial, cost_unknown = _cost_parts(cost)
        abnormal = status not in ("ok", "cancelled")
        if abnormal:
            # 异常 child 的 cost 不可信；保留 unit 明细但不计入 total。
            child_cost = None
            child_partial = True
            child_unknown = True
        else:
            child_cost = (next(iter(units.values())) if len(units) == 1
                          else None)
            child_partial = usage is None or cost is None or cost_partial
            child_unknown = cost is None or cost_unknown
        ordered[key] = {
            "child_scope_id": scope_id,
            "session_id": session_id,
            "subagent_id": subagent_id,
            "status": status,
            "usage": dict(usage) if isinstance(usage, Mapping) else None,
            "cost": child_cost,
            "unit_costs": units,
            "partial": child_partial,
            "unknown": child_unknown,
        }
    children = list(ordered.values())
    partial = own_partial or any(c["partial"] for c in children)
    unknown = own_unknown or any(c["unknown"] for c in children)

    total_usage = dict(own_usage)
    for child in children:
        u = child.get("usage") or {}
        for key, value in u.items():
            if isinstance(value, (int, float)):
                total_usage[key] = int(total_usage.get(key) or 0) + int(value)

    # total 只汇总已知单 unit；不同 unit 或 unknown 绝不隐式相加/当 0。
    unit_costs: dict[str, float] = {}
    for units in (own_units,
                  *[c["unit_costs"] for c in children
                    if c["cost"] is not None]):
        if len(units) != 1:
            continue
        for unit, amount in units.items():
            unit_costs[unit] = unit_costs.get(unit, 0.0) + amount
    if len(unit_costs) == 1:
        total_cost = next(iter(unit_costs.values()))
    elif not unit_costs and not partial and not unknown:
        total_cost = 0.0          # 空 own + 无 child = 已知空
    else:
        total_cost = None
    return {
        "own": {"usage": own_usage, "cost": own_cost,
                "unit_costs": own_units,
                "partial": own_partial, "unknown": own_unknown},
        "children": children,
        "child_scope_ids": list(dict.fromkeys(
            c["child_scope_id"] for c in children if c["child_scope_id"])),
        "total": {"usage": total_usage, "cost": total_cost,
                  "unit_costs": unit_costs},
        "partial": partial,
        "unknown": unknown,
    }


__all__ = ["derive_parent_cost"]
