"""完整成本账本与 resume 投影（OUT-000654 / PLAN-000415）。

锁定：
- T1：新 TurnCost 绑定真实 assistant event_id/turn_id/step_index；
- T2：历史 cost 行使用完整 CostLedger（窗口外历史不丢），旧 event_id=None
  按可见 assistant 有序后缀映射；
- T3：cost_report 使用完整事件真源，cost_data 作为校验缓存；
- T5：旧会话缺 cost_data 时从完整 EventArchive 重建（不从窗口 usage 猜）；
- 恢复后新轮 = 历史完整 total + 本轮新增；历史 entries 不回溯改写。

运行：python tests/test_cost_ledger_resume.py
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401

from deeparche.core.context import ContextManager, ConversationEvent  # noqa: E402
from deeparche.core.types import Part, Turn, Usage  # noqa: E402
from deeparche.llm.pricing import (  # noqa: E402
    CostTracker, ModelPricing, PricingSnapshot, cost_of)
from deeparche.orch.event_journal import EventJournal  # noqa: E402
from deeparche.orch.session import FileSessionStore  # noqa: E402
from deeparche.orch.transcript import DisplayProjector, visible_count  # noqa: E402
from deeparche.orch.turn import run_turn  # noqa: E402
from deeparche.product.api.runtime import CostRuntime  # noqa: E402
from deeparche.product.orch.actions.helpers import _cost_rows  # noqa: E402
from deeparche.product.orch.transcript_view import to_messages  # noqa: E402
from deeparche.tests.support.context_fixture import prompt_spec_dict  # noqa: E402

PRICING = ModelPricing(input_price=1.0, output_price=2.0, symbol="$")


def _root() -> Path:
    return Path(tempfile.mkdtemp(prefix="cost_ledger_")) / "sessions"


def _usage(i: int) -> Usage:
    return Usage(input_tokens=1000 + i, output_tokens=10, calls=1)


def _snapshot(u: Usage, at: float) -> dict:
    return PricingSnapshot.capture(
        PRICING, u, at=at, provider="p", model="m",
        source="configured").to_dict()


def _build_store(*, pairs: int = 12, compact_at: int = 8,
                 save_cost: bool = True, with_pricing: bool = True,
                 drop_cached_turns: int = 0) -> dict:
    store = FileSessionStore(_root())
    compact_at = min(compact_at, pairs - 1)
    ctx = ContextManager("SYS")
    journal = EventJournal(store.sessions_dir, "s1")
    ctx.attach_event_journal(journal)
    ctx.ensure_epoch("SYS", [])
    tracker = CostTracker(pricing=PRICING)
    user_ids: dict[str, str] = {}
    assistant_ids: list[str] = []
    for i in range(pairs):
        ctx.add_user(f"u{i}")
        user_ids[f"u{i}"] = str(ctx.turns[-1].event_id)
        u = _usage(i)
        ev = ctx.add_assistant(
            Turn(role="assistant", parts=[Part(type="text", text=f"a{i}")]),
            usage=u, step_usages=[u],
            step_pricing=([_snapshot(u, 1000.0 + i)] if with_pricing else None),
            context_window=200_000)
        assistant_ids.append(ev.event_id)
        tracker.add(u, at=1000.0 + i, elapsed=1.0, context_sample=True,
                    last_call=u, steps=[u])
        assert tracker.bind_last_turn(ev.event_id)
    ctx.build_request(mark_sent=True)
    ctx.mark_delivered()
    ctx.apply_compaction({
        "summary": "SUM", "source": "model", "index": 1,
        "tail_start_id": user_ids[f"u{compact_at}"],
        "pinned_ids": [user_ids["u0"]], "prefix_ids": [],
    })
    ctx.flush_event_journal()
    events = list(journal.iter_events())
    ledger = ctx.export_usage()
    journal.close()
    cost_data = tracker.to_dict() if save_cost else {}
    if drop_cached_turns:
        raw = cost_data.get("structured") or {}
        turns = list(raw.get("turn_costs") or [])
        raw["turn_costs"] = turns[drop_cached_turns:]
        raw["entries"] = [e for t in raw["turn_costs"]
                          for e in (t.get("entries") or [])]
        cost_data["structured"] = raw
    store.save_index(
        "s1", system_prompt="SYS", system_spec=prompt_spec_dict("SYS"),
        cost_data=cost_data,
        checkpoint={"usage_ledger": ledger},
        message_count=visible_count(DisplayProjector.project(events)),
        count_is_estimate=False)
    return {"store": store, "tracker": tracker, "events": events,
            "assistant_ids": assistant_ids, "ledger": ledger,
            "cost_data": cost_data}


def _visible_msgs(events: list[dict]) -> list[dict]:
    records = DisplayProjector.project(events)
    return to_messages(records)


def _host(loaded: dict, cost_data: dict, journal=None) -> SimpleNamespace:
    tracker = CostTracker.from_dict(cost_data, pricing=PRICING)
    context = SimpleNamespace(
        events=loaded.get("events") or [],
        event_journal=journal,
        usage_records=lambda: (loaded.get("checkpoint") or {}).get(
            "usage_ledger") or {})
    host = SimpleNamespace(
        context=context,
        cost_tracker=tracker,
        components=SimpleNamespace(
            compaction=SimpleNamespace(max_tokens=200_000)),
        loop=SimpleNamespace(capabilities={}),
        _subagent_mgr=None,
        _model_calls=None,
        assembly=None)
    return host


def test_new_session_zero_and_one_turn_multi_step():
    """A：新会话 total=0；一轮多 API step 只追加一个 TurnCost。"""
    tracker = CostTracker(pricing=PRICING)
    assert tracker.total_cost == 0.0
    assert tracker.structured_turns == []
    u1 = Usage(input_tokens=1_000_000, output_tokens=0, calls=1)
    u2 = Usage(input_tokens=0, output_tokens=1_000_000, calls=1)
    total = Usage()
    total.add(u1)
    total.add(u2)
    tracker.add(total, steps=[u1, u2], last_call=u2)
    assert len(tracker.structured_turns) == 1, tracker.structured_turns
    turn = tracker.structured_turns[0]
    assert len(turn.entries) == 2, turn
    assert [e.step_index for e in turn.entries] == [0, 1]
    assert tracker.total_cost == 3.0, tracker.total_cost
    print("✅ A：新会话 total=0；多 step 单 TurnCost")


def test_run_turn_binds_real_assistant_event():
    """T1：run_turn 在 assistant 事件 durable 后绑定 event_id/turn_id。"""
    from dataclasses import dataclass

    ctx = ContextManager("SYS")
    ctx.ensure_epoch("SYS", [])
    tracker = CostTracker(pricing=PRICING)

    @dataclass
    class _Mgr:
        saved: dict

        def save_index(self, session_id, **kwargs):
            self.saved = dict(kwargs)

    mgr = _Mgr(saved={})
    assistant_holder: dict = {}

    def _consume(loop, user_input, media_parts, subagent_mgr, cost_tracker,
                 _msgs):
        ctx.add_user(user_input)
        u = _usage(50)
        ev = ctx.add_assistant(
            Turn(role="assistant", parts=[Part(type="text", text="ok")]),
            usage=u, step_usages=[u],
            step_pricing=[_snapshot(u, 1050.0)], context_window=200_000)
        assistant_holder["id"] = ev.event_id
        cost_tracker.add(u, at=1050.0, elapsed=1.0, context_sample=True,
                         last_call=u, steps=[u])
        return "ok", [], "", {}

    run_turn(
        loop=None, user_input="hello", messages_log=[],
        session=SimpleNamespace(system_message="SYS", checkpoint={}),
        session_mgr=mgr, current_session_id="s1",
        components=SimpleNamespace(), cost_tracker=tracker,
        args=SimpleNamespace(), consume=_consume, context=ctx)
    eid = assistant_holder["id"]
    saved = (mgr.saved.get("cost_data") or {}).get("structured") or {}
    turns = saved.get("turn_costs") or []
    assert len(turns) == 1, turns
    entries = turns[0].get("entries") or []
    assert entries and entries[0]["event_id"] == eid, entries
    assert entries[0]["turn_id"] == eid, entries
    assert entries[0]["step_index"] == 0, entries
    print("✅ T1：run_turn 绑定真实 assistant event_id/turn_id")


def test_resume_window_rows_use_full_ledger():
    """B/T2：有 compaction window 的 resume，历史行累计含窗口前 baseline。"""
    built = _build_store()
    loaded = built["store"].load_window("s1")
    assert loaded and loaded["windowed"] is True, loaded
    cost_data = loaded["cost_data"]
    turns = (cost_data.get("structured") or {}).get("turn_costs") or []
    assert len(turns) == 12, len(turns)
    tracker = CostTracker.from_dict(cost_data, pricing=PRICING)
    full_total = tracker.total_cost
    msgs = _visible_msgs(loaded["events"])
    rows = _cost_rows(_host(loaded, cost_data), msgs)
    assert rows, rows
    assert len(rows) < 12, "窗口只应可见尾部/钉住轮次"
    last_row = rows[msgs_assistant_last(msgs)]
    assert f"累计费用   ${full_total:.4f}" in last_row, last_row
    # 累计单调不回落
    accs = [float(re.search(r"累计费用\s+\$([0-9.]+)", rows[eid]).group(1))
            for eid in rows]
    assert accs == sorted(accs), accs
    # 窗口 usage_ledger 有界，但账本仍是完整 12 轮
    assert len(built["ledger"]) < 12, built["ledger"]
    print("✅ B/T2：窗口外历史进入历史行累计；usage_ledger 有界")


def msgs_assistant_last(msgs: list[dict]) -> str:
    ids = [m["event_id"] for m in msgs
           if m.get("role") == "assistant" and not m.get("tool_calls")]
    assert ids, msgs
    return ids[-1]


def test_old_none_event_ids_ordered_suffix_mapping():
    """T2/T5：旧 event_id=None 按可见 assistant 有序后缀映射。"""
    tracker = CostTracker(pricing=PRICING)
    for i in range(12):
        u = _usage(i)
        tracker.add(u, at=1000.0 + i, elapsed=1.0, context_sample=True,
                    last_call=u, steps=[u])
    assert all(not e.event_id for t in tracker.structured_turns
               for e in t.entries)
    msgs = [{"role": "assistant", "content": f"a{i}",
             "event_id": f"a{i}"} for i in range(9, 12)]
    host = SimpleNamespace(
        cost_tracker=tracker,
        context=SimpleNamespace(events=(), usage_records=lambda: {}),
        components=SimpleNamespace(
            compaction=SimpleNamespace(max_tokens=200_000)),
        loop=SimpleNamespace(capabilities={}))
    rows = _cost_rows(host, msgs)
    assert list(rows) == ["a9", "a10", "a11"], rows
    assert f"累计费用   ${tracker.total_cost:.4f}" in rows["a11"], rows["a11"]
    print("✅ T2/T5：旧 event_id=None → 可见 assistant 有序后缀映射")


def test_resume_new_turn_adds_only_new_cost():
    """C：恢复后新轮 = 历史 total + 本轮；历史 entries 不变。"""
    built = _build_store(pairs=5)
    data = built["cost_data"]
    tracker = CostTracker.from_dict(data, pricing=PRICING)
    history = tuple(tracker.structured_turns)
    base = tracker.total_cost
    u = _usage(99)
    tracker.add(u, at=2000.0, elapsed=1.0, context_sample=True,
                last_call=u, steps=[u])
    tracker.bind_last_turn("evt-new")
    expected = base + cost_of(u, PRICING, at=2000.0)
    assert abs(tracker.total_cost - expected) < 1e-12, tracker.total_cost
    assert tuple(tracker.structured_turns[:len(history)]) == history
    assert tracker.structured_turns[-1].entries[0].event_id == "evt-new"
    print("✅ C：恢复后新轮只加本轮；历史 entries 不变")


def test_repeated_resume_no_double_count():
    """D：重复 resume/restore 不 double count。"""
    built = _build_store(pairs=5)
    data = built["cost_data"]
    a = CostTracker.from_dict(data, pricing=PRICING)
    b = CostTracker.from_dict(data, pricing=PRICING)
    assert a.total_cost == b.total_cost == built["tracker"].total_cost
    for _ in range(3):
        a.restore_from(data)
    assert a.total_cost == built["tracker"].total_cost
    assert len(a.structured_turns) == 5
    print("✅ D：重复 resume/restore 不 double count")


def test_missing_cost_data_rebuilt_from_archive():
    """E：缺 cost_data 从完整 events 重建（structured entries 可用）。"""
    built = _build_store(pairs=6, compact_at=4, save_cost=False)
    loaded = built["store"].load_window("s1")
    cost_data = loaded["cost_data"]
    turns = (cost_data.get("structured") or {}).get("turn_costs") or []
    assert cost_data.get("schema") == 2, cost_data
    assert len(turns) == 6, turns
    assert all(e.get("event_id") for t in turns for e in t.get("entries") or [])
    # 与直接跑 tracker 的总成本一致（记录时 pricing 快照，不按当前重估）
    rebuilt = CostTracker.from_dict(cost_data, pricing=PRICING)
    assert abs(rebuilt.total_cost - built["tracker"].total_cost) < 1e-12
    print("✅ E：缺 cost_data → 完整 events 重建（entries/event_id 在场）")


def test_unverified_when_ledger_cannot_map():
    """G：账本无法映射/无条目 ⇒ 可见行显式 UNVERIFIED，不静默。"""
    built = _build_store(pairs=3, compact_at=2, save_cost=False,
                         with_pricing=False)
    loaded = built["store"].load_window("s1")
    msgs = _visible_msgs(loaded["events"])
    rows = _cost_rows(_host(loaded, loaded["cost_data"]), msgs)
    ids = [m["event_id"] for m in msgs
           if m.get("role") == "assistant" and not m.get("tool_calls")]
    assert ids and all("UNVERIFIED" in rows.get(eid, "") for eid in ids), rows
    print("✅ G：无法映射/无条目 → 可见 UNVERIFIED")


def test_cost_report_full_archive_and_cache_mismatch():
    """T3：cost_report 用完整事件真源；cost_data 校验不一致可见。"""
    built = _build_store(pairs=10, compact_at=7)
    pulled = EventJournal(built["store"].sessions_dir, "s1")
    try:
        loaded = built["store"].load_window("s1")
        host = _host(loaded, loaded["cost_data"], journal=pulled)
        view = CostRuntime(host)
        report = view.cost_report()
        assert len(report.turn_costs) == 10, len(report.turn_costs)
        expected = built["tracker"].total_cost
        assert abs(float(report.totals_by_unit["USD"].amount) - expected) < 1e-12
        again = view.cost_report()
        assert again.totals_by_unit == report.totals_by_unit
        assert len(again.entries) == len(report.entries)
    finally:
        pulled.close()
    # cost_data 被截断（少 3 轮）：事件为准 + mismatch 诊断
    bad = _build_store(pairs=10, compact_at=7, drop_cached_turns=3)
    pulled2 = EventJournal(bad["store"].sessions_dir, "s1")
    try:
        loaded2 = bad["store"].load_window("s1")
        report2 = CostRuntime(
            _host(loaded2, loaded2["cost_data"], journal=pulled2)).cost_report()
        assert len(report2.turn_costs) == 10, len(report2.turn_costs)
        kinds = [d.get("kind") for d in report2.diagnostics]
        assert "cost_data_mismatch" in kinds, kinds
        assert report2.partial is True
    finally:
        pulled2.close()
    print("✅ T3：完整事件真源 + cost_data 校验（mismatch 可见）")


def _append_completed_metas(journal, assistant_ids: list[str]) -> None:
    """在 journal 尾部补 sys_turn_meta（生产 run_turn 的 durable UI 权威）。

    测试用 _build_store 直接写 assistant 事件，不经过 run_turn；补 meta 让
    StepCostView 的 G4 completed 判定与真实回合一致（cost_data 不变）。
    """
    max_seq = max((int(ev.get("seq") or 0) for ev in journal.iter_events()),
                  default=0)
    for i, eid in enumerate(assistant_ids, start=1):
        journal.append(ConversationEvent(
            event_id=f"meta-{i}", seq=max_seq + i, kind="sys_turn_meta",
            payload={"target_event_id": eid, "stopped": False,
                     "duration_ms": 1}, ts=""), critical=True)


def test_cost_steps_projection_same_source_json_readonly():
    """P1：cost_steps 与 cost_report 同源；JSON；只读；resume/压缩后完整。"""
    built = _build_store(pairs=6, compact_at=4)
    journal = EventJournal(built["store"].sessions_dir, "s1")
    try:
        loaded = built["store"].load_window("s1")
        host = _host(loaded, loaded["cost_data"], journal=journal)
        host.session_id = "s1"
        _append_completed_metas(journal, list(built["assistant_ids"]))
        view = CostRuntime(host)
        tracker_before = host.cost_tracker.to_dict()
        events_before = list(host.context.events)

        data = view.cost_steps(limit=100)
        assert data["schema"] == 1 and data["session_id"] == "s1", data
        assert len(data["steps"]) == len(built["assistant_ids"]) == 6, data
        assert all(s["state"] == "completed" for s in data["steps"]), data
        assert [s["turn_id"] for s in data["steps"]] == \
            list(built["assistant_ids"]), data

        report = view.cost_report()
        assert len(report.turn_costs) == 6, report
        assert "cost_data_mismatch" not in [
            d.get("kind") for d in report.diagnostics], report.diagnostics
        totals: dict[str, Decimal] = {}
        for step in data["steps"]:
            if step["total"]:
                unit = step["total"]["unit"]
                totals[unit] = (totals.get(unit, Decimal(0))
                                + Decimal(step["total"]["amount"]))
        assert totals == {u: m.amount
                          for u, m in report.totals_by_unit.items()}, totals
        entries = {(e.turn_id, e.step_index): e for e in report.entries}
        for step in data["steps"]:
            entry = entries[(step["turn_id"], step["step_index"])]
            assert step["pricing_snapshot"] == entry.pricing.to_dict(), step
            assert step["total"] == (entry.total.to_dict()
                                     if entry.total else None), step

        # JSON 可序列化（Usage/Money/Decimal 全部 DTO 化）。
        payload = json.dumps(data)
        assert '"schema": 1' in payload and '"steps"' in payload

        # 只读：tracker/cost_data 视图与事件源不被改写。
        assert host.cost_tracker.to_dict() == tracker_before
        assert list(host.context.events) == events_before

        # keepalive 不属于 step（不读 tracker 账本，不混入）。
        host.cost_tracker.add_keepalive(
            Usage(input_tokens=1, output_tokens=1, calls=1), cost=0.1)
        assert len(view.cost_steps(limit=100)["steps"]) == 6

        # 压缩窗口外历史仍完整（journal 全量），重复查询稳定。
        assert view.cost_steps(limit=100) == view.cost_steps(limit=100)

        # 当前 partial：默认 recent limit completed + partial；turn_id 含
        # partial；before 游标不包含游标之后的 partial。
        max_seq = max(int(ev.get("seq") or 0)
                      for ev in journal.iter_events())
        u = _usage(77)
        journal.append(ConversationEvent(
            event_id="u-part", seq=max_seq + 1, kind="turn",
            payload={"turn": {"role": "user", "parts": []}}, ts=""),
            critical=True)
        journal.append(ConversationEvent(
            event_id="a-part", seq=max_seq + 2, kind="turn",
            payload={"turn": {"role": "assistant", "parts": []},
                     "usage": u.to_dict(), "step_usages": [u.to_dict()],
                     "step_pricing": [_snapshot(u, 3000.0)]}, ts=""),
            critical=True)
        part = view.cost_steps(limit=1)
        assert len(part["steps"]) == 2, part
        assert part["steps"][-1]["state"] == "partial", part
        assert part["steps"][0]["state"] == "completed", part
        assert part["partial"]["assistant_event_id"] == "a-part", part

        filtered = view.cost_steps(
            limit=100, turn_id=built["assistant_ids"][1])
        assert {s["turn_id"] for s in filtered["steps"]} == {
            built["assistant_ids"][1], None}, filtered
        older = view.cost_steps(
            limit=100, before_step_id=part["steps"][0]["step_id"])
        assert older["steps"] and all(
            s["state"] == "completed" for s in older["steps"]), older
        print("✅ P1：cost_steps/cost_report 同源 + JSON + 只读 + "
              "resume/压缩 + partial 分页")
    finally:
        journal.close()


def test_cost_steps_hot_context_event_query():
    """P1：event_id/step_id 热窗口查询；不触发全量；历史一致；无效 ID 显式。"""
    from deeparche.llm.pricing import TurnCost
    from deeparche.product.orch.cost_view import (
        STEP_COST_SOURCE_HISTORY, STEP_COST_SOURCE_HOT_CONTEXT)

    ctx = ContextManager("SYS")
    ctx.ensure_epoch("SYS", [])
    ctx.add_user("u0")
    u0 = _usage(0)
    a0 = ctx.add_assistant(
        Turn(role="assistant", parts=[Part(type="text", text="a0")]),
        usage=u0, step_usages=[u0, _usage(1)],
        step_pricing=[_snapshot(u0, 1.0), _snapshot(_usage(1), 2.0)],
        context_window=200_000)
    ctx.append_control("sys_turn_meta", {
        "target_event_id": a0.event_id, "stopped": False,
        "duration_ms": 1}, critical=True)
    u1_ev = ctx.add_user("u1")
    u1 = _usage(2)
    a1 = ctx.add_assistant(
        Turn(role="assistant", parts=[Part(type="text", text="a1")]),
        usage=u1, step_usages=[u1],
        step_pricing=[_snapshot(u1, 3.0)])
    u2_ev = ctx.add_user("u2")
    u2 = _usage(3)
    a2 = ctx.add_assistant(
        Turn(role="assistant", parts=[Part(type="text", text="a2")]),
        usage=u2, step_usages=[u2])
    events = tuple(ctx.events)
    host = SimpleNamespace(
        context=SimpleNamespace(events=events, event_journal=None),
        session_id="s-hot",
        cost_tracker=CostTracker(pricing=PRICING),
        components=SimpleNamespace(
            compaction=SimpleNamespace(max_tokens=200_000)),
        loop=SimpleNamespace(capabilities={}),
        _subagent_mgr=None, _model_calls=None, assembly=None)

    class _NoFull(CostRuntime):
        def _full_cost_events(self):
            raise AssertionError("hot 查询不得调用 _full_cost_events")

    # 命中：不调用全量；只投影该 assistant 事件。
    hot = _NoFull(host).cost_steps(event_id=a0.event_id)
    assert hot["source"] == STEP_COST_SOURCE_HOT_CONTEXT, hot
    assert [s["step_id"] for s in hot["steps"]] == [
        f"{a0.event_id}:0", f"{a0.event_id}:1"], hot
    assert all(s["state"] == "completed" for s in hot["steps"]), hot

    # step_id 精确过滤单 step。
    one = _NoFull(host).cost_steps(step_id=f"{a0.event_id}:1")
    assert [s["step_id"] for s in one["steps"]] == [
        f"{a0.event_id}:1"], one
    assert one["steps"][0]["step_index"] == 1

    # 历史页与 hot 结果一致（同一事件行；历史页含 partial 行不参与比较）。
    full = CostRuntime(host).cost_steps(limit=100)
    assert full["source"] == STEP_COST_SOURCE_HISTORY, full
    hist_rows = [s for s in full["steps"]
                 if s["assistant_event_id"] == a0.event_id]
    assert hist_rows == hot["steps"], (hist_rows, hot["steps"])
    by_turn = CostRuntime(host).cost_steps(limit=100, turn_id=a0.event_id)
    turn_rows = [s for s in by_turn["steps"]
                 if s["assistant_event_id"] == a0.event_id]
    assert turn_rows == hot["steps"], (turn_rows, hot["steps"])

    # done.cost.entries 契约：当前轮 entries 与 hot step 一一对应。
    raw = next(ev.to_dict() for ev in ctx.events
               if ev.event_id == a0.event_id)
    turn_cost = TurnCost.from_event(raw, owner="main")
    assert [e.entry_id for e in turn_cost.entries] == [
        s["step_id"] for s in hot["steps"]]
    assert [e.usage.to_dict() for e in turn_cost.entries] == [
        s["usage"] for s in hot["steps"]]
    assert [(e.total.to_dict() if e.total else None)
            for e in turn_cost.entries] == [s["total"] for s in hot["steps"]]

    # 无 meta 的中间/当前 assistant ⇒ partial（turn_id=None）。
    part = _NoFull(host).cost_steps(event_id=a1.event_id)
    assert [s["state"] for s in part["steps"]] == ["partial"], part
    assert part["steps"][0]["turn_id"] is None, part
    assert part["partial"]["assistant_event_id"] == a1.event_id, part
    assert part["partial"]["user_event_id"] == u1_ev.event_id, part

    # 缺 pricing ⇒ UNVERIFIED（step 可见，金额不伪造）。
    unpriced = _NoFull(host).cost_steps(event_id=a2.event_id)
    step = unpriced["steps"][0]
    assert step["pricing_snapshot"] is None and step["total"] is None, step
    assert step["unpriced"] is True and step["state"] == "partial", step
    assert unpriced["partial"]["user_event_id"] == u2_ev.event_id, unpriced
    assert [d["kind"] for d in unpriced["diagnostics"]] == [
        "pricing_missing"], unpriced

    # 未命中：显式 not_in_hot_context；不自动全量扫描（_NoFull 不抛）。
    miss = _NoFull(host).cost_steps(event_id="evt-not-in-window")
    assert miss["steps"] == [], miss
    assert miss["source"] == STEP_COST_SOURCE_HOT_CONTEXT, miss
    assert [d["kind"] for d in miss["diagnostics"]] == [
        "not_in_hot_context"], miss

    # 无效 ID：格式/歧义/不存在的 step_index 全部 fail-visible。
    for kwargs in (
            {"event_id": ""},
            {"step_id": "bad"},
            {"step_id": f"{a0.event_id}:x"},
            {"step_id": f"{a0.event_id}:-1"},
            {"event_id": a0.event_id, "step_id": f"{a1.event_id}:0"},
            {"event_id": a0.event_id, "turn_id": "t"}):
        try:
            CostRuntime(host).cost_steps(**kwargs)
        except ValueError:
            pass
        else:
            raise AssertionError(f"必须 ValueError: {kwargs}")
    missing = CostRuntime(host).cost_steps(step_id=f"{a0.event_id}:9")
    assert missing["steps"] == [], missing
    assert [d["kind"] for d in missing["diagnostics"]] == [
        "step_index_not_found"], missing

    # 只读：热查询不改写事件源；结果可 JSON 序列化。
    assert tuple(ctx.events) == events
    json.dumps(hot)
    json.dumps(miss)
    print("✅ P1：hot event/step 查询不扫全量 + 历史一致 + done entries + "
          "无效 ID 显式")


def test_cli_startup_banner_before_history():
    """T4：启动恢复顺序 = startup 投影 → 恢复提示 → 历史/成本回放。"""
    from deeparche.tests import test_cli_config_workspace as cli_fixture
    cli_fixture._seed_user_level()
    proj = Path(tempfile.mkdtemp(prefix="cli_startup_order_"))
    os.environ["CLI_CFG_KEY"] = "k"
    try:
        cli_fixture._make_session(proj, "sess-fixed")
        rc, out = cli_fixture._run_argv(proj, ["--session", "sess-fixed"])
        assert rc == 0, out[-1000:]
        i_banner = out.find("DeepArche ")
        i_resume = out.find("恢复会话: sess-fixed")
        i_hist = out.find("已恢复的对话")
        assert i_banner >= 0 and i_resume > i_banner and i_hist > i_resume, \
            (i_banner, i_resume, i_hist, out[-1200:])
    finally:
        os.environ.pop("CLI_CFG_KEY", None)
    print("✅ T4：startup 投影 → 恢复提示 → 历史回放")


def main() -> int:
    tests = [
        test_new_session_zero_and_one_turn_multi_step,
        test_run_turn_binds_real_assistant_event,
        test_resume_window_rows_use_full_ledger,
        test_old_none_event_ids_ordered_suffix_mapping,
        test_resume_new_turn_adds_only_new_cost,
        test_repeated_resume_no_double_count,
        test_missing_cost_data_rebuilt_from_archive,
        test_unverified_when_ledger_cannot_map,
        test_cost_report_full_archive_and_cache_mismatch,
        test_cost_steps_projection_same_source_json_readonly,
        test_cost_steps_hot_context_event_query,
        test_cli_startup_banner_before_history,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    if failed:
        print(f"\n成本账本 resume 测试: {len(tests) - failed}/{len(tests)} 通过，"
              f"{failed} 失败")
        return 1
    print(f"\n成本账本 resume 测试全部通过 ✅（{len(tests)} 项）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
