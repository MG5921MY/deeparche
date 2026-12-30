"""产品成本只读派生视图（DEC-000130 成本独立记账；StepCostView 2026-12-13）。

事实源：
- 父自身成本 = 父 `cost_data`（assistant usage 投影）；父 /cost 仅自身；
- 子成本独立记账：由**名单条目 id + 子会话 cost_data** 派生，owner=`subagent:<id>`；
  不读父事件流旧子结果摘要（不解析不迁移）、不并入父 total/账本；
- step 成本 = EventLog assistant 事件的 `step_usages/step_pricing` 派生
  （`StepCostView`：state/partial/owner/session/pagination——产品查询语义）；
  复用 llm 通用计费原语，不新增第二价格实现。

视图只读；缺失/异常的子成本标 `partial/unknown`，不伪造 0。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Iterable

from deeparche.core.types import Usage
from deeparche.llm.pricing import (
    CostComponent, CostEntry, Money, PricingSnapshot)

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


def load_child_cost_data(session_mgr: Any,
                         session_id: str) -> dict | None:
    """只读加载子会话 cost_data（load_window 只读；不取 writer lease/不写盘）。"""
    if session_mgr is None or not str(session_id or "").strip():
        return None
    loader = getattr(session_mgr, "load_window", None)
    if not callable(loader):
        return None
    try:
        loaded = loader(str(session_id))
    except Exception:                                       # noqa: BLE001
        return None
    if not isinstance(loaded, Mapping):
        return None
    archive = (loaded.get("event_archive")
               if isinstance(loaded, Mapping) else None)
    try:
        cost = loaded.get("cost_data")
        return dict(cost) if isinstance(cost, Mapping) else None
    finally:
        if archive is not None:
            try:
                archive.close()
            except Exception:                               # noqa: BLE001
                pass


def derive_child_cost(cost_data: Any) -> dict:
    """子会话 cost_data → 独立成本行（缺失/legacy/multi-unit = partial/unknown）。"""
    if not isinstance(cost_data, Mapping):
        return {"usage": None, "cost": None, "unit_costs": {},
                "partial": True, "unknown": True}
    units, cost_partial, cost_unknown = _cost_parts(cost_data)
    raw_usage = cost_data.get("total")
    usage = dict(raw_usage) if isinstance(raw_usage, Mapping) else None
    cost = (next(iter(units.values())) if len(units) == 1 else None)
    partial = usage is None or cost is None or cost_partial
    unknown = cost is None or cost_unknown
    return {"usage": usage, "cost": cost, "unit_costs": units,
            "partial": partial, "unknown": unknown}


def roster_child_cost_rows(session_mgr: Any,
                           roster_entries: Iterable[dict]) -> list[dict]:
    """/cost 独立子代理成本行（名单 + 子会话 cost_data；不并入父 total）。"""
    rows: list[dict] = []
    for entry in roster_entries or ():
        if not isinstance(entry, Mapping):
            continue
        sid = str(entry.get("subagent_id") or "").strip()
        if not sid:
            continue
        cost_data = load_child_cost_data(session_mgr, sid)
        info = derive_child_cost(cost_data)
        rows.append({
            "subagent_id": sid,
            "label": str(entry.get("label") or ""),
            "status": str(entry.get("display_status")
                           or entry.get("status") or ""),
            "owner": f"subagent:{sid}",
            **info,
        })
    return rows


def cost_entries_from_cost_data(cost_data: Any, *, owner: str) -> list[Any]:
    """从子会话 cost_data 取结构化 entries 并加 owner 作用域（不并入父账本）。"""
    if not isinstance(cost_data, Mapping):
        return []
    from dataclasses import replace

    out: list[Any] = []
    structured = cost_data.get("structured")
    structured = structured if isinstance(structured, Mapping) else {}
    for raw in (structured.get("entries") or []):
        if isinstance(raw, Mapping):
            entry = CostEntry.from_dict(dict(raw))
            if entry is not None:
                out.append(replace(
                    entry, owner=owner,
                    entry_id=f"{owner}:{entry.entry_id}"))
    keepalive = cost_data.get("keepalive")
    keepalive = keepalive if isinstance(keepalive, Mapping) else {}
    for raw in (keepalive.get("entries") or []):
        if isinstance(raw, Mapping):
            entry = CostEntry.from_dict(dict(raw))
            if entry is not None:
                out.append(replace(
                    entry, owner=owner,
                    entry_id=f"{owner}:{entry.entry_id}"))
    return out


def subagent_cost_entries(session_mgr: Any,
                          roster_entries: Iterable[dict]) -> list[Any]:
    """cost_report extra entries：名单 + 子会话 cost_data 派生（owner=subagent:<id>）。"""
    out: list[Any] = []
    for entry in roster_entries or ():
        if not isinstance(entry, Mapping):
            continue
        sid = str(entry.get("subagent_id") or "").strip()
        if not sid:
            continue
        cost_data = load_child_cost_data(session_mgr, sid)
        if cost_data is None:
            continue
        out.extend(cost_entries_from_cost_data(
            cost_data, owner=f"subagent:{sid}"))
    return out


# ---------------------------------------------------------------------------
# Step 成本只读投影（DEC-000139 / PLAN-000438 P1）
#
# EventLog assistant 事件（usage/step_usages/step_pricing/step_reported_cost）
# 派生 per-step 视图；单一派生、不回写、不按当前价重估。step_usages 是
# 累计列表——每个用户轮只取**最后一个带 usage 的 assistant 事件**的完整
# 列表，避免跨事件重复累计（与 terminal_turn_events 同口径）。
# ---------------------------------------------------------------------------

STEP_COST_SCHEMA = 1
STEP_COST_SOURCE_HISTORY = "history"
STEP_COST_SOURCE_HOT_CONTEXT = "hot_context"
STEP_STATE_COMPLETED = "completed"
STEP_STATE_PARTIAL = "partial"
STEP_STATE_CANCELLED = "cancelled"
STEP_STATES = (STEP_STATE_COMPLETED, STEP_STATE_PARTIAL, STEP_STATE_CANCELLED)


@dataclass(frozen=True)
class StepCost:
    """单个 LLM API step 的只读成本投影（EventLog 真源派生）。"""

    step_id: str
    turn_id: str | None
    assistant_event_id: str
    step_index: int
    owner: str
    usage: Usage
    pricing_snapshot: PricingSnapshot | None
    components: tuple[CostComponent, ...]
    total: Money | None
    priced: bool
    unpriced: bool
    state: str
    # 排序坐标（事件 seq + step_index；事件缺 seq 时用输入顺序）——不序列化。
    source_seq: int = field(default=0, compare=False, repr=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "turn_id": self.turn_id,
            "assistant_event_id": self.assistant_event_id,
            "step_index": int(self.step_index),
            "owner": self.owner,
            "usage": self.usage.to_dict(),
            "pricing_snapshot": (self.pricing_snapshot.to_dict()
                                 if self.pricing_snapshot is not None else None),
            "components": [c.to_dict() for c in self.components],
            "total": self.total.to_dict() if self.total is not None else None,
            "priced": bool(self.priced),
            "unpriced": bool(self.unpriced),
            "state": self.state,
        }


@dataclass(frozen=True)
class StepCostView:
    """cost.steps 只读页（session 级元数据 + step 列表 + 分页/诊断）。"""

    schema: int
    session_id: str
    owner: str
    steps: tuple[StepCost, ...]
    partial: dict[str, Any] | None
    diagnostics: tuple[dict[str, Any], ...]
    next_before_step_id: str | None
    has_more: bool
    # "history" = 完整事件页；"hot_context" = 当前 Context 单事件查询。
    source: str = STEP_COST_SOURCE_HISTORY

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": int(self.schema),
            "session_id": self.session_id,
            "owner": self.owner,
            "steps": [s.to_dict() for s in self.steps],
            "partial": dict(self.partial) if self.partial is not None else None,
            "diagnostics": [dict(d) for d in self.diagnostics],
            "next_before_step_id": self.next_before_step_id,
            "has_more": bool(self.has_more),
            "source": self.source,
        }


def _step_event_dict(raw: Any) -> dict[str, Any] | None:
    if hasattr(raw, "to_dict"):
        raw = raw.to_dict()
    return raw if isinstance(raw, dict) else None


def _step_turn_role(event: dict[str, Any]) -> str:
    payload = event.get("payload")
    turn = payload.get("turn") if isinstance(payload, Mapping) else None
    if not isinstance(turn, Mapping):
        return ""
    return str(turn.get("role") or "")


def _collect_step_turns(events: Any) -> tuple[list[dict[str, Any]], dict[str, dict]]:
    """按用户轮分组 turn 事件，并收集 sys_turn_meta（target → payload）。"""
    metas: dict[str, dict] = {}
    turns: list[dict[str, Any]] = []
    pending: dict[str, Any] | None = None
    for order, raw in enumerate(events or ()):
        event = _step_event_dict(raw)
        if event is None:
            continue
        kind = str(event.get("kind") or "")
        if kind == "sys_turn_meta":
            payload = event.get("payload")
            if isinstance(payload, Mapping):
                target = payload.get("target_event_id")
                if isinstance(target, str) and target:
                    metas[target] = dict(payload)
            continue
        if kind != "turn":
            continue
        role = _step_turn_role(event)
        if role == "user":
            if pending is not None:
                turns.append(pending)
            pending = {
                "user_event_id": str(event.get("event_id") or ""),
                "assistants": [],
            }
            continue
        if role == "assistant":
            if pending is None:
                pending = {"user_event_id": None, "assistants": []}
            pending["assistants"].append((order, event))
    if pending is not None:
        turns.append(pending)
    return turns, metas


def _step_source_assistant(assistants: list) -> tuple[int, dict] | None:
    """轮内最后一个带 usage 的 assistant 事件（累计 step_usages 的完整源）。"""
    for order, event in reversed(assistants):
        payload = event.get("payload")
        if isinstance(payload, Mapping) and isinstance(
                payload.get("usage"), Mapping):
            return order, event
    return None


def _step_turn_state(source: dict | None, metas: Mapping[str, dict]
                     ) -> tuple[str, str | None]:
    """G4：completed = 终止 assistant + 成功 meta；stopped = cancelled。"""
    if source is None:
        return STEP_STATE_PARTIAL, None
    event_id = str(source.get("event_id") or "")
    meta = metas.get(event_id)
    if isinstance(meta, Mapping) and "stopped" in meta:
        if bool(meta.get("stopped")):
            return STEP_STATE_CANCELLED, event_id
        return STEP_STATE_COMPLETED, event_id
    return STEP_STATE_PARTIAL, None


def _project_step_event(event: dict[str, Any], *, state: str,
                        turn_id: str | None, owner: str, sort_seq: int,
                        diagnostics: list[dict[str, Any]]
                        ) -> list[StepCost]:
    """把一条 assistant 事件的最新完整 step_usages 投影为 StepCost 列表。"""
    payload = event.get("payload")
    payload = payload if isinstance(payload, Mapping) else {}
    event_id = str(event.get("event_id") or "")
    steps_raw = payload.get("step_usages")
    if not isinstance(steps_raw, list):
        diagnostics.append({
            "kind": "step_usages_missing",
            "event_id": event_id,
            "message": "事件无 step_usages——不生成 step 成本",
        })
        return []
    if not steps_raw:
        diagnostics.append({
            "kind": "step_usages_empty",
            "event_id": event_id,
            "message": "事件 step_usages 为空——不生成 step 成本",
        })
        return []
    pricing_raw = payload.get("step_pricing")
    pricing_raw = pricing_raw if isinstance(pricing_raw, list) else []
    reported_raw = payload.get("step_reported_cost")
    reported_raw = reported_raw if isinstance(reported_raw, list) else []

    out: list[StepCost] = []
    for step_index, item in enumerate(steps_raw):
        if not isinstance(item, dict):
            diagnostics.append({
                "kind": "step_usage_invalid",
                "event_id": event_id,
                "step_index": int(step_index),
                "message": "step_usages 条目不是对象——该下标不生成 step",
            })
            continue
        usage = Usage.from_dict(item)
        snapshot = (PricingSnapshot.from_dict(pricing_raw[step_index])
                    if step_index < len(pricing_raw) else None)
        step_id = f"{event_id}:{step_index}"
        reported = (reported_raw[step_index]
                    if step_index < len(reported_raw)
                    else getattr(usage, "cost", None))
        if snapshot is None:
            diagnostics.append({
                "kind": "pricing_missing",
                "event_id": event_id,
                "step_index": int(step_index),
                "message": "step 缺少可用 pricing 快照——该 step 金额 UNVERIFIED",
            })
            out.append(StepCost(
                step_id=step_id, turn_id=turn_id,
                assistant_event_id=event_id, step_index=step_index,
                owner=owner, usage=usage, pricing_snapshot=None,
                components=(), total=None, priced=False, unpriced=True,
                state=state, source_seq=sort_seq,
            ))
            continue
        entry = CostEntry.from_step(
            usage, snapshot, entry_id=step_id, owner=owner,
            turn_id=(turn_id or ""), event_id=(event_id or None),
            step_index=step_index, reported_cost=reported)
        out.append(StepCost(
            step_id=step_id, turn_id=turn_id,
            assistant_event_id=event_id, step_index=step_index,
            owner=owner, usage=usage, pricing_snapshot=snapshot,
            components=entry.components, total=entry.total,
            priced=entry.priced, unpriced=not entry.priced,
            state=state, source_seq=sort_seq,
        ))
    return out


def _hot_event_lookup(events: Any, event_id: str
                      ) -> tuple[tuple[int, dict, str | None] | None,
                                 bool, dict | None]:
    """热窗口扫描：目标 assistant 事件、是否出现过、目标 sys_turn_meta。

    只读当前 Context 事件；不触碰 EventJournal/全量历史。
    """
    seen = False
    current_user: str | None = None
    found: tuple[int, dict, str | None] | None = None
    meta: dict | None = None
    for order, raw in enumerate(events or ()):
        event = _step_event_dict(raw)
        if event is None:
            continue
        eid = str(event.get("event_id") or "")
        if eid == event_id:
            seen = True
        kind = str(event.get("kind") or "")
        if kind == "sys_turn_meta":
            payload = event.get("payload")
            if isinstance(payload, Mapping) and str(
                    payload.get("target_event_id") or "") == event_id:
                meta = dict(payload)
            continue
        if kind != "turn":
            continue
        role = _step_turn_role(event)
        if role == "user":
            current_user = eid
        elif role == "assistant" and eid == event_id:
            found = (int(order), event, current_user)
    return found, seen, meta


def build_hot_step_cost_view(
        events: Any, *, event_id: str, step_index: int | None = None,
        session_id: str = "", owner: str = "main") -> StepCostView:
    """当前 Context 热窗口的单事件投影（不触发全量 EventLog 重建）。

    - ``event_id`` 只接受当前热窗口内的 assistant turn 事件；命中时只投影
      该事件的 ``step_usages/step_pricing``（不调用 ``_full_cost_events``）；
    - 未命中返回 ``steps=[]`` + ``not_in_hot_context`` 诊断，不自动全量扫描；
      历史查询必须显式走 ``turn_id``/无 event 的完整事件页；
    - ``step_index`` 精确过滤单个 step；事件中不存在该下标时显式诊断；
    - 事件查询返回该事件的 step（不使用 limit/before 分页）；
    - state 由同一热窗口内的 ``sys_turn_meta`` 决定：有 meta ->
      completed/cancelled；无 meta/中间 assistant -> partial。
    """
    if not isinstance(event_id, str) or not event_id:
        raise ValueError(f"非法 event_id={event_id!r}")
    if step_index is not None and (
            not isinstance(step_index, int) or isinstance(step_index, bool)
            or step_index < 0):
        raise ValueError(f"非法 step_index={step_index!r}")
    owner = str(owner or "main")
    session_id = str(session_id or "")
    diagnostics: list[dict[str, Any]] = []

    found, seen, meta = _hot_event_lookup(events, event_id)
    if found is None:
        diagnostics.append({
            "kind": ("not_assistant_event" if seen
                     else "not_in_hot_context"),
            "event_id": event_id,
            "message": (
                "event_id 在热窗口内但不是 assistant turn 事件——不生成 step"
                if seen else
                "event_id 不在当前 Context 热窗口——不自动全量扫描；"
                "历史查询请用 turn_id 或无 event_id 的完整事件页"),
        })
        if step_index is not None:
            diagnostics[-1]["step_id"] = f"{event_id}:{step_index}"
        return StepCostView(
            schema=STEP_COST_SCHEMA, session_id=session_id, owner=owner,
            steps=(), partial=None, diagnostics=tuple(diagnostics),
            next_before_step_id=None, has_more=False,
            source=STEP_COST_SOURCE_HOT_CONTEXT)

    order, event, user_event_id = found
    state, turn_id = _step_turn_state(
        event, {event_id: meta} if isinstance(meta, Mapping) else {})
    seq = event.get("seq")
    try:
        sort_seq = int(seq) if int(seq) > 0 else int(order)
    except (TypeError, ValueError):
        sort_seq = int(order)
    steps = _project_step_event(
        event, state=state, turn_id=turn_id, owner=owner,
        sort_seq=sort_seq, diagnostics=diagnostics)

    partial_meta: dict[str, Any] | None = None
    if state == STEP_STATE_PARTIAL:
        partial_meta = {
            "turn_id": None,
            "user_event_id": user_event_id,
            "assistant_event_id": event_id,
            "step_count": int(len(steps)),
            "state": STEP_STATE_PARTIAL,
        }

    if step_index is not None:
        matched = [s for s in steps if int(s.step_index) == int(step_index)]
        if not matched:
            diagnostics.append({
                "kind": "step_index_not_found",
                "event_id": event_id,
                "step_id": f"{event_id}:{int(step_index)}",
                "step_index": int(step_index),
                "message": "该事件 step_usages 中不存在此下标——不伪造 step",
            })
        steps = matched

    return StepCostView(
        schema=STEP_COST_SCHEMA, session_id=session_id, owner=owner,
        steps=tuple(steps), partial=partial_meta,
        diagnostics=tuple(diagnostics), next_before_step_id=None,
        has_more=False, source=STEP_COST_SOURCE_HOT_CONTEXT)


def build_step_cost_view(events: Any, *, session_id: str = "",
                         owner: str = "main", limit: int = 50,
                         turn_id: str | None = None,
                         before_step_id: str | None = None) -> StepCostView:
    """EventLog 全量事件 → StepCostView（只读；不写盘/不重算历史）。

    默认返回最近 ``limit`` 个 completed/cancelled step + 当前 partial step；
    ``turn_id`` 只过滤 finalized 轮次（partial 仍随当前轮可见）；
    ``before_step_id`` 按事件 seq + step_index 取更旧一页。
    """
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
        raise ValueError(f"非法 step limit={limit!r}")
    owner = str(owner or "main")
    diagnostics: list[dict[str, Any]] = []
    turns, metas = _collect_step_turns(events)

    all_steps: list[StepCost] = []
    finalized_turn_ids: set[str] = set()
    last_state = STEP_STATE_PARTIAL
    last_turn: dict[str, Any] | None = None
    last_source_event_id: str | None = None
    last_step_count = 0
    for turn in turns:
        source = _step_source_assistant(turn["assistants"])
        source_event = source[1] if source is not None else None
        state, event_turn_id = _step_turn_state(source_event, metas)
        if state in (STEP_STATE_COMPLETED, STEP_STATE_CANCELLED):
            finalized_turn_ids.add(str(event_turn_id or ""))
        steps = []
        if source_event is not None:
            order, event = source
            seq = event.get("seq")
            try:
                sort_seq = int(seq) if int(seq) > 0 else int(order)
            except (TypeError, ValueError):
                sort_seq = int(order)
            steps = _project_step_event(
                event, state=state, turn_id=event_turn_id, owner=owner,
                sort_seq=sort_seq, diagnostics=diagnostics)
            all_steps.extend(steps)
        last_state = state
        last_turn = turn
        last_source_event_id = (str(source_event.get("event_id") or "")
                                if source_event is not None else None)
        last_step_count = len(steps)

    partial_meta: dict[str, Any] | None = None
    if last_state == STEP_STATE_PARTIAL and last_turn is not None:
        partial_meta = {
            "turn_id": None,
            "user_event_id": last_turn.get("user_event_id"),
            "assistant_event_id": last_source_event_id,
            "step_count": int(last_step_count),
            "state": STEP_STATE_PARTIAL,
        }

    if turn_id is not None:
        if str(turn_id) not in finalized_turn_ids:
            diagnostics.append({
                "kind": "turn_id_not_found",
                "turn_id": str(turn_id),
                "message": "turn_id 不是本会话已完成/取消轮次——只返回 partial",
            })

    def _ordered(steps: list[StepCost]) -> list[StepCost]:
        return sorted(steps, key=lambda s: (s.source_seq, s.step_index))

    final_steps = _ordered([s for s in all_steps
                            if s.state != STEP_STATE_PARTIAL])
    partial_steps = _ordered([s for s in all_steps
                              if s.state == STEP_STATE_PARTIAL])

    if before_step_id is not None:
        ordered = _ordered(final_steps + partial_steps)
        cursor = next((i for i, s in enumerate(ordered)
                       if s.step_id == str(before_step_id)), None)
        if cursor is None:
            diagnostics.append({
                "kind": "before_step_id_unknown",
                "before_step_id": str(before_step_id),
                "message": "分页游标不在当前可见 step 中——返回空页",
            })
            final_steps, partial_steps = [], []
        else:
            kept = ordered[:cursor]
            final_steps = [s for s in kept
                           if s.state != STEP_STATE_PARTIAL]
            partial_steps = [s for s in kept
                             if s.state == STEP_STATE_PARTIAL]

    if turn_id is not None:
        final_steps = [s for s in final_steps if s.turn_id == str(turn_id)]

    candidates = _ordered(final_steps + partial_steps)
    page_final = final_steps[-limit:]
    page = _ordered(page_final + partial_steps)

    next_before_step_id = None
    has_more = False
    if page and candidates:
        first_id = page[0].step_id
        index = next((i for i, s in enumerate(candidates)
                      if s.step_id == first_id), None)
        if index is not None and index > 0:
            has_more = True
            next_before_step_id = candidates[index - 1].step_id

    return StepCostView(
        schema=STEP_COST_SCHEMA,
        session_id=str(session_id or ""),
        owner=owner,
        steps=tuple(page),
        partial=partial_meta,
        diagnostics=tuple(diagnostics),
        next_before_step_id=next_before_step_id,
        has_more=has_more,
        source=STEP_COST_SOURCE_HISTORY,
    )


__all__ = [
    "STEP_COST_SCHEMA",
    "STEP_COST_SOURCE_HISTORY",
    "STEP_COST_SOURCE_HOT_CONTEXT",
    "STEP_STATE_CANCELLED",
    "STEP_STATE_COMPLETED",
    "STEP_STATE_PARTIAL",
    "STEP_STATES",
    "StepCost",
    "StepCostView",
    "build_hot_step_cost_view",
    "build_step_cost_view",
    "cost_entries_from_cost_data",
    "derive_child_cost",
    "load_child_cost_data",
    "roster_child_cost_rows",
    "subagent_cost_entries",
]
