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
PRICING_CACHE = ModelPricing(
    input_price=1.0, output_price=2.0, reasoning_price=3.0,
    cache_read_price=0.1, cache_write_price=0.5, symbol="$")


def _root() -> Path:
    return Path(tempfile.mkdtemp(prefix="cost_ledger_")) / "sessions"


def _usage(i: int) -> Usage:
    return Usage(input_tokens=1000 + i, output_tokens=10, calls=1)


def _snapshot(u: Usage, at: float, pricing: ModelPricing = PRICING) -> dict:
    return PricingSnapshot.capture(
        pricing, u, at=at, provider="p", model="m",
        source="configured").to_dict()


def _build_store(*, pairs: int = 12, compact_at: int = 8,
                 save_cost: bool = True, with_pricing: bool = True,
                 drop_cached_turns: int = 0,
                 pricing: ModelPricing = PRICING,
                 usage_factory=None) -> dict:
    store = FileSessionStore(_root())
    compact_at = min(compact_at, pairs - 1)
    ctx = ContextManager("SYS")
    journal = EventJournal(store.sessions_dir, "s1")
    ctx.attach_event_journal(journal)
    ctx.ensure_epoch("SYS", [])
    tracker = CostTracker(pricing=pricing)
    user_ids: dict[str, str] = {}
    assistant_ids: list[str] = []
    make_usage = usage_factory or _usage
    for i in range(pairs):
        ctx.add_user(f"u{i}")
        user_ids[f"u{i}"] = str(ctx.turns[-1].event_id)
        u = make_usage(i)
        ev = ctx.add_assistant(
            Turn(role="assistant", parts=[Part(type="text", text=f"a{i}")]),
            usage=u, step_usages=[u],
            step_pricing=([_snapshot(u, 1000.0 + i, pricing)]
                          if with_pricing else None),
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
    """T3/U3：默认读派生账本；verify=True 完整事件校验；不一致可观测。"""
    from deeparche.product.harness import CostReportInfo

    built = _build_store(pairs=10, compact_at=7)
    pulled = EventJournal(built["store"].sessions_dir, "s1")
    try:
        loaded = built["store"].load_window("s1")
        host = _host(loaded, loaded["cost_data"], journal=pulled)
        view = CostRuntime(host)
        report = view.cost_report()
        assert isinstance(report, CostReportInfo)
        assert report.turn_count == 10, report.turn_count
        assert report.source == "derived" and report.verified is False
        expected = built["tracker"].total_cost
        assert abs(float(report.totals_by_unit["USD"]) - expected) < 1e-12
        assert report.usage.input_tokens == built["tracker"].total.input_tokens
        assert report.usage.output_tokens == built["tracker"].total.output_tokens
        again = view.cost_report()
        assert again.totals_by_unit == report.totals_by_unit
        assert again.usage == report.usage
        assert again.turn_count == report.turn_count
        verified = view.cost_report(verify=True)
        assert verified.source == "events" and verified.verified is True
        assert verified.turn_count == 10
        assert verified.totals_by_unit == report.totals_by_unit
        assert verified.by_owner == report.by_owner
        assert "cost_data_mismatch" not in [
            d.get("kind") for d in verified.diagnostics]
        assert report.to_dict()["schema"] == 1
        json.dumps(report.to_dict())
    finally:
        pulled.close()
    # cost_data 被截断（少 3 轮）：默认派生 + 诊断；verify 以事件为准 + mismatch
    bad = _build_store(pairs=10, compact_at=7, drop_cached_turns=3)
    pulled2 = EventJournal(bad["store"].sessions_dir, "s1")
    try:
        loaded2 = bad["store"].load_window("s1")
        host2 = _host(loaded2, loaded2["cost_data"], journal=pulled2)
        report2 = CostRuntime(host2).cost_report()
        assert report2.turn_count == 7, report2.turn_count
        kinds2 = [d.get("kind") for d in report2.diagnostics]
        assert "cost_ledger_inconsistent" in kinds2, kinds2
        assert report2.partial is True
        verified2 = CostRuntime(host2).cost_report(verify=True)
        assert verified2.turn_count == 10, verified2.turn_count
        kinds = [d.get("kind") for d in verified2.diagnostics]
        assert "cost_data_mismatch" in kinds, kinds
        assert verified2.partial is True
        expected = bad["tracker"].total_cost
        assert abs(float(verified2.totals_by_unit["USD"]) - expected) < 1e-12
    finally:
        pulled2.close()
    print("✅ T3/U3：默认派生账本 + verify 事件校验（mismatch 可见）")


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
        assert data.page.schema == 1 and data.page.session_id == "s1", data
        assert len(data.items) == len(built["assistant_ids"]) == 6, data
        assert all(s.state == "completed" for s in data.items), data
        assert [s.turn_id for s in data.items] == \
            list(built["assistant_ids"]), data

        report = view.cost_report()
        assert report.turn_count == 6, report
        assert "cost_data_mismatch" not in [
            d.get("kind") for d in report.diagnostics], report.diagnostics
        totals: dict[str, Decimal] = {}
        for step in data.items:
            if step.total:
                unit = step.total.unit
                totals[unit] = (totals.get(unit, Decimal(0))
                                + Decimal(step.total.amount))
        assert {u: format(a, "f") for u, a in totals.items()} == \
            report.totals_by_unit, totals
        from deeparche.llm.pricing import TurnCost
        raw_by_id = {str(e["event_id"]): e for e in built["events"]}
        for step in data.items:
            raw = raw_by_id[step.turn_id]
            entry = TurnCost.from_event(raw, owner="main").entries[
                step.step_index]
            assert step.pricing_snapshot.to_dict() == \
                entry.pricing.to_dict(), step
            assert (step.total.to_dict() if step.total else None) == \
                (entry.total.to_dict() if entry.total else None), step

        # JSON 可序列化（Usage/Money/Decimal 全部 DTO 化）。
        payload = json.dumps([row.to_dict() for row in data.items])
        assert '"usage"' in payload and '"total"' in payload

        # 只读：tracker/cost_data 视图与事件源不被改写。
        assert host.cost_tracker.to_dict() == tracker_before
        assert list(host.context.events) == events_before

        # keepalive 不属于 step（不读 tracker 账本，不混入）。
        host.cost_tracker.add_keepalive(
            Usage(input_tokens=1, output_tokens=1, calls=1), cost=0.1)
        assert len(view.cost_steps(limit=100).items) == 6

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
        assert len(part.items) == 2, part
        assert part.items[-1].state == "partial", part
        assert part.items[0].state == "completed", part
        assert part.page.partial["assistant_event_id"] == "a-part", part

        filtered = view.cost_steps(
            limit=100, turn_id=built["assistant_ids"][1])
        assert {s.turn_id for s in filtered.items} == {
            built["assistant_ids"][1], None}, filtered
        older = view.cost_steps(
            limit=100, before_step_id=part.items[0].step_id)
        assert older.items and all(
            s.state == "completed" for s in older.items), older
        older_partial = view.cost_steps(
            limit=100, before_step_id="a-part:0")
        assert len(older_partial.items) == 6
        assert all(s.state == "completed" for s in older_partial.items)
        assert older_partial.page.partial["assistant_event_id"] == "a-part"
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
    assert hot.page.source == STEP_COST_SOURCE_HOT_CONTEXT, hot
    assert [s.step_id for s in hot.items] == [
        f"{a0.event_id}:0", f"{a0.event_id}:1"], hot
    assert all(s.state == "completed" for s in hot.items), hot

    # step_id 精确过滤单 step。
    one = _NoFull(host).cost_steps(step_id=f"{a0.event_id}:1")
    assert [s.step_id for s in one.items] == [
        f"{a0.event_id}:1"], one
    assert one.items[0].step_index == 1

    # 历史页与 hot 结果一致（同一事件行；历史页含 partial 行不参与比较）。
    full = CostRuntime(host).cost_steps(limit=100)
    assert full.page.source == STEP_COST_SOURCE_HISTORY, full
    hist_rows = [s for s in full.items
                 if s.assistant_event_id == a0.event_id]
    assert hist_rows == list(hot.items), (hist_rows, hot.items)
    by_turn = CostRuntime(host).cost_steps(limit=100, turn_id=a0.event_id)
    turn_rows = [s for s in by_turn.items
                 if s.assistant_event_id == a0.event_id]
    assert turn_rows == list(hot.items), (turn_rows, hot.items)

    # done.cost.entries 契约：当前轮 entries 与 hot step 一一对应。
    raw = next(ev.to_dict() for ev in ctx.events
               if ev.event_id == a0.event_id)
    turn_cost = TurnCost.from_event(raw, owner="main")
    assert [e.entry_id for e in turn_cost.entries] == [
        s.step_id for s in hot.items]
    assert [e.usage.to_dict() for e in turn_cost.entries] == [
        s.usage.to_dict() for s in hot.items]
    assert [(e.total.to_dict() if e.total else None)
            for e in turn_cost.entries] == [
        (s.total.to_dict() if s.total else None) for s in hot.items]

    # 无 meta 的中间/当前 assistant ⇒ partial（turn_id=None）。
    part = _NoFull(host).cost_steps(event_id=a1.event_id)
    assert [s.state for s in part.items] == ["partial"], part
    assert part.items[0].turn_id is None, part
    assert part.page.partial["assistant_event_id"] == a1.event_id, part
    assert part.page.partial["user_event_id"] == u1_ev.event_id, part

    # 缺 pricing ⇒ UNVERIFIED（step 可见，金额不伪造）。
    unpriced = _NoFull(host).cost_steps(event_id=a2.event_id)
    step = unpriced.items[0]
    assert step.pricing_snapshot is None and step.total is None, step
    assert step.unpriced is True and step.state == "partial", step
    assert unpriced.page.partial["user_event_id"] == u2_ev.event_id, unpriced
    assert [d["kind"] for d in unpriced.page.diagnostics] == [
        "pricing_missing"], unpriced

    # 未命中：显式 not_in_hot_context；不自动全量扫描（_NoFull 不抛）。
    miss = _NoFull(host).cost_steps(event_id="evt-not-in-window")
    assert miss.items == (), miss
    assert miss.page.source == STEP_COST_SOURCE_HOT_CONTEXT, miss
    assert [d["kind"] for d in miss.page.diagnostics] == [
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
    assert missing.items == (), missing
    assert [d["kind"] for d in missing.page.diagnostics] == [
        "step_index_not_found"], missing

    # 只读：热查询不改写事件源；结果可 JSON 序列化。
    assert tuple(ctx.events) == events
    json.dumps([row.to_dict() for row in hot.items])
    json.dumps([row.to_dict() for row in miss.items])
    print("✅ P1：hot event/step 查询不扫全量 + 历史一致 + done entries + "
          "无效 ID 显式")


def test_cost_report_dto_default_no_full_events_and_turns():
    """U3：公共冻结 DTO；默认不重放全量事件；turns/steps 分页无重复漏项。"""
    import dataclasses
    from dataclasses import FrozenInstanceError

    from deeparche.core.types import Usage as InternalUsage
    from deeparche.llm.pricing import (
        CostEntry,
        CostTracker as InternalTracker,
        Money as InternalMoney,
        PricingSnapshot as InternalSnapshot,
        SessionCostReport as InternalReport,
        TurnCost as InternalTurnCost,
    )
    from deeparche.product.harness import (
        CostPageMeta,
        CostReportInfo,
        PageResult,
        TurnCostInfo,
        UsageInfo,
    )
    from deeparche.product.orch.cost_presenter import present_turn_cost_info
    from deeparche.product.orch.cost_view import build_step_cost_view

    built = _build_store(pairs=6, compact_at=4)
    journal = EventJournal(built["store"].sessions_dir, "s1")
    try:
        loaded = built["store"].load_window("s1")
        hit = _host(loaded, loaded["cost_data"], journal=journal)
        hit.session_id = "s1"
        _append_completed_metas(journal, list(built["assistant_ids"]))

        class _NoFull(CostRuntime):
            def _full_cost_events(self):
                raise AssertionError("默认 cost API 不得调用 _full_cost_events")

            def _full_events(self):
                raise AssertionError("默认 cost API 不得调用 _full_events")

        view = _NoFull(hit)
        report = view.cost_report()
        assert isinstance(report, CostReportInfo)
        assert dataclasses.is_dataclass(report)
        try:
            report.source = "x"
        except FrozenInstanceError:
            pass
        else:
            raise AssertionError("CostReportInfo 必须冻结")
        assert report.source == "derived" and report.verified is False
        assert report.session_id == "s1"
        assert report.turn_count == 6
        assert report.partial is False and report.diagnostics == ()
        assert report.turn_rows == ()
        assert abs(float(report.totals_by_unit["USD"])
                   - built["tracker"].total_cost) < 1e-12
        assert report.by_owner["main"]["USD"] == report.totals_by_unit["USD"]
        assert report.usage.input_tokens == \
            built["tracker"].total.input_tokens
        assert report.usage.calls == built["tracker"].total.calls
        assert report.unpriced == 0
        payload = report.to_dict()
        assert "entries" not in payload
        json.dumps(payload)

        def _no_internal(value):
            if isinstance(value, (InternalTracker, InternalReport,
                                  InternalTurnCost, InternalUsage,
                                  InternalMoney, InternalSnapshot, CostEntry)):
                raise AssertionError(f"公共 DTO 泄漏内部对象: {type(value)}")
            if dataclasses.is_dataclass(value):
                for fld in dataclasses.fields(value):
                    _no_internal(getattr(value, fld.name))
            elif isinstance(value, dict):
                for item in value.values():
                    _no_internal(item)
            elif isinstance(value, (list, tuple)):
                for item in value:
                    _no_internal(item)

        _no_internal(report)
        _no_internal(report.to_dict())

        rows_report = view.cost_report(include_turn_rows=True)
        assert len(rows_report.turn_rows) == 6
        assert rows_report.turn_rows_has_more is False
        assert [r.turn_id for r in rows_report.turn_rows] == \
            list(built["assistant_ids"])
        assert all(isinstance(r, TurnCostInfo) and r.text
                   for r in rows_report.turn_rows)
        vis_msgs = _visible_msgs(loaded["events"])
        cli_rows = _cost_rows(hit, vis_msgs)
        for row in rows_report.turn_rows:
            assert isinstance(row.usage, UsageInfo)
            assert row.step_ids and all(":" in sid for sid in row.step_ids)
            if row.event_id in cli_rows:
                assert row.text == cli_rows[row.event_id], (
                    row.event_id, row.text, cli_rows[row.event_id])

        turns = view.cost_turns(limit=2)
        assert isinstance(turns, PageResult)
        assert isinstance(turns.page, CostPageMeta)
        assert len(turns.items) == 2 and turns.page.has_more is True
        assert [r.turn_id for r in turns.items] == \
            list(built["assistant_ids"])[-2:]
        for row in turns.items:
            if row.event_id in cli_rows:
                assert row.text == cli_rows[row.event_id], (
                    row.event_id, row.text, cli_rows[row.event_id])
        pages = [turns]
        cursor = (turns.page.next_cursor.value
                  if turns.page.next_cursor is not None else None)
        while cursor is not None:
            page = view.cost_turns(limit=2, before_turn_id=cursor)
            pages.append(page)
            cursor = (page.page.next_cursor.value
                      if page.page.next_cursor is not None else None)
            assert len(pages) < 10
        collected_ids: list[str] = []
        for page in reversed(pages):
            collected_ids.extend(r.turn_id for r in page.items)
        assert collected_ids == list(built["assistant_ids"]), collected_ids
        assert len(collected_ids) == len(set(collected_ids))
        unknown_turn = view.cost_turns(
            limit=2, before_turn_id="evt-does-not-exist")
        assert unknown_turn.items == () and unknown_turn.page.has_more is False
        assert [d["kind"] for d in unknown_turn.page.diagnostics] == [
            "before_turn_id_unknown"]
        for bad_limit in (0, -1, True, "2"):
            try:
                view.cost_turns(limit=bad_limit)
            except ValueError:
                pass
            else:
                raise AssertionError(f"必须 ValueError: limit={bad_limit!r}")

        full_steps = build_step_cost_view(
            list(journal.iter_events()), session_id="s1", owner="main",
            limit=3)

        def _sig(row):
            return (
                row.step_id, row.turn_id, row.assistant_event_id,
                row.step_index, row.state, row.usage.to_dict(),
                row.total.to_dict() if row.total else None,
                bool(row.priced), bool(row.unpriced))

        steps = view.cost_steps(limit=3)
        assert isinstance(steps, PageResult)
        assert isinstance(steps.page, CostPageMeta)
        assert all(s.text == present_turn_cost_info(s)
                   for s in steps.items)
        assert [_sig(s) for s in steps.items] == \
            [_sig(s) for s in full_steps.steps]
        assert ((steps.page.next_cursor.value
                 if steps.page.next_cursor is not None else None)
                == full_steps.next_before_step_id)
        assert steps.page.has_more == full_steps.has_more
        assert steps.page.partial == full_steps.partial
        step_pages = [steps]
        step_cursor = steps.items[0].step_id if steps.items else None
        while step_cursor is not None:
            page = view.cost_steps(limit=2, before_step_id=step_cursor)
            if not page.items:
                break
            step_pages.append(page)
            step_cursor = page.items[0].step_id
            assert len(step_pages) < 20
        step_ids: list[str] = []
        for page in reversed(step_pages):
            step_ids.extend(s.step_id for s in page.items)
        assert len(step_ids) == len(set(step_ids))
        assert set(step_ids) == {f"{eid}:0"
                                 for eid in built["assistant_ids"]}
        filtered = view.cost_steps(
            limit=100, turn_id=built["assistant_ids"][1])
        full_filtered = build_step_cost_view(
            list(journal.iter_events()), session_id="s1", owner="main",
            limit=100, turn_id=built["assistant_ids"][1])
        assert [_sig(s) for s in filtered.items] == \
            [_sig(s) for s in full_filtered.steps]

        verified = CostRuntime(hit).cost_report(verify=True)
        assert verified.source == "events" and verified.verified is True
        assert verified.turn_count == report.turn_count == 6
        assert verified.usage == report.usage
        assert verified.totals_by_unit == report.totals_by_unit
        assert verified.by_owner == report.by_owner
        assert verified.unpriced == report.unpriced
        assert "cost_data_mismatch" not in [
            d.get("kind") for d in verified.diagnostics]

        # include_turn_rows 超限有界（不隐式返回全部历史 turns）。
        many = CostTracker(pricing=PRICING)
        for i in range(60):
            u = _usage(i)
            many.add(u, at=1000.0 + i, elapsed=1.0, last_call=u, steps=[u])
        many_host = SimpleNamespace(
            context=SimpleNamespace(events=(), event_journal=None,
                                    usage_records=lambda: {}),
            cost_tracker=many, components=SimpleNamespace(
                compaction=SimpleNamespace(max_tokens=200_000)),
            loop=SimpleNamespace(capabilities={}), _subagent_mgr=None,
            _model_calls=None, assembly=None, session_id="many")
        bounded = CostRuntime(many_host).cost_report(include_turn_rows=True)
        assert len(bounded.turn_rows) == 50
        assert bounded.turn_rows_has_more is True
        assert bounded.turn_rows_next_before_turn_id
        assert bounded.turn_count == 60
        print("✅ U3：DTO 冻结/无内部泄漏 + 默认不重放全量 + turns/steps "
              "游标分页无重复漏项 + presenter 单源")
    finally:
        journal.close()


def test_cost_report_ledger_missing_corrupt_diagnostics():
    """U3：派生账本缺失/损坏/不一致 fail-visible；verify 事件权威。"""
    import copy

    from deeparche.core.context import ConversationEvent
    from deeparche.product.harness import CostReportInfo

    built = _build_store(pairs=4, compact_at=2)
    journal = EventJournal(built["store"].sessions_dir, "s1")
    try:
        loaded = built["store"].load_window("s1")
        good_host = _host(loaded, loaded["cost_data"], journal=journal)
        good_report = CostRuntime(good_host).cost_report()
        assert good_report.turn_count == 4 and good_report.partial is False

        # 1) 缺失账本：host 只有空 tracker，但事件有 usage。
        missing_host = _host(loaded, {}, journal=journal)
        missing = CostRuntime(missing_host).cost_report()
        assert isinstance(missing, CostReportInfo)
        assert missing.turn_count == 0 and missing.partial is True
        kinds = [d.get("kind") for d in missing.diagnostics]
        assert "cost_ledger_missing" in kinds, kinds
        missing_v = CostRuntime(missing_host).cost_report(verify=True)
        assert missing_v.turn_count == 4 and missing_v.partial is True
        vkinds = [d.get("kind") for d in missing_v.diagnostics]
        assert "cost_data_mismatch" in vkinds, vkinds
        assert missing_v.totals_by_unit == good_report.totals_by_unit

        # 2) structured 损坏：malformed 可见；verify 仍以事件为准。
        corrupt_data = copy.deepcopy(built["cost_data"])
        corrupt_data["structured"] = {"turn_costs": "bad", "entries": []}
        corrupt_host = _host(loaded, corrupt_data, journal=journal)
        corrupt = CostRuntime(corrupt_host).cost_report()
        assert corrupt.turn_count == 0 and corrupt.partial is True
        ckinds = [d.get("kind") for d in corrupt.diagnostics]
        assert "cost_ledger_malformed" in ckinds, ckinds
        corrupt_v = CostRuntime(corrupt_host).cost_report(verify=True)
        assert corrupt_v.turn_count == 4 and corrupt_v.partial is True
        assert "cost_data_mismatch" in [
            d.get("kind") for d in corrupt_v.diagnostics]
        assert corrupt_v.totals_by_unit == good_report.totals_by_unit

        # 3) total 与 per_turn 不一致：inconsistent 可见。
        bad_total = copy.deepcopy(built["cost_data"])
        bad_total["total"]["input_tokens"] = 1
        total_host = _host(loaded, bad_total, journal=journal)
        total_report = CostRuntime(total_host).cost_report()
        assert total_report.partial is True
        tkinds = [d.get("kind") for d in total_report.diagnostics]
        assert "cost_ledger_inconsistent" in tkinds, tkinds

        # 4) 旧式未绑定轮次：默认不可声称事件校验通过。
        unbound_tracker = CostTracker(pricing=PRICING)
        u = _usage(9)
        unbound_tracker.add(u, at=1.0, elapsed=1.0, last_call=u, steps=[u])
        unbound_host = SimpleNamespace(
            context=SimpleNamespace(events=[], event_journal=journal,
                                    usage_records=lambda: {}),
            cost_tracker=unbound_tracker, components=SimpleNamespace(
                compaction=SimpleNamespace(max_tokens=200_000)),
            loop=SimpleNamespace(capabilities={}), _subagent_mgr=None,
            _model_calls=None, assembly=None, session_id="s1")
        unbound = CostRuntime(unbound_host).cost_report()
        assert unbound.turn_count == 1 and unbound.partial is True
        assert "cost_ledger_unbound_turns" in [
            d.get("kind") for d in unbound.diagnostics]
        assert CostRuntime(unbound_host).cost_report(verify=True).turn_count \
            == 4
        print("✅ U3：派生账本缺失/损坏/不一致/未绑定诊断可见；verify 事件权威")
    finally:
        journal.close()


def test_cost_verify_parity_fork_revert_reset_child_compaction_cache():
    """U3：fork/revert/reset/child/compaction/cache token 默认 vs verify 等价。"""
    import copy

    from deeparche.core.context import ConversationEvent
    from deeparche.llm.pricing import CostEntry, SessionCostReport
    from deeparche.orch.session import rebuild_cost_data
    from deeparche.product.harness import CostReportInfo

    def _cache_usage(i: int) -> Usage:
        return Usage(
            input_tokens=1000 + i, output_tokens=50, reasoning_tokens=10,
            cache_read_tokens=600, cache_miss_tokens=400 + i,
            cache_write_tokens=10, calls=1)

    def _canonical(report: CostReportInfo):
        return (report.turn_count, report.usage.to_dict(),
                report.totals_by_unit,
                {k: dict(v) for k, v in report.by_owner.items()},
                report.unpriced_usage, report.mixed_currency)

    built = _build_store(pairs=8, compact_at=5, pricing=PRICING_CACHE,
                         usage_factory=_cache_usage)
    journal = EventJournal(built["store"].sessions_dir, "s1")
    try:
        loaded = built["store"].load_window("s1")
        assert loaded.get("windowed") is True
        host = _host(loaded, built["cost_data"], journal=journal)
        host.session_id = "s1"
        view = CostRuntime(host)
        derived = view.cost_report()
        assert derived.turn_count == 8 and derived.partial is False
        assert derived.usage.cache_read_tokens == 8 * 600
        assert derived.usage.cache_miss_tokens == sum(400 + i for i in range(8))
        assert derived.usage.cache_write_tokens == 8 * 10
        assert derived.usage.reasoning_tokens == 8 * 10
        verified = view.cost_report(verify=True)
        assert verified.verified is True and verified.partial is False
        assert _canonical(verified) == _canonical(derived)
        assert "cost_data_mismatch" not in [
            d.get("kind") for d in verified.diagnostics]

        # revert/reset 控制事件不改变已发生成本（事件真源与派生账本均不变）。
        max_seq = max(int(ev.get("seq") or 0)
                      for ev in journal.iter_events())
        journal.append(ConversationEvent(
            event_id="rev-1", seq=max_seq + 1, kind="sys_revert",
            payload={"target_event_id": built["assistant_ids"][-1]},
            ts=""), critical=True)
        journal.append(ConversationEvent(
            event_id="reset-1", seq=max_seq + 2, kind="sys_reset",
            payload={"reason": "test"}, ts=""), critical=True)
        after_controls = view.cost_report()
        after_controls_v = view.cost_report(verify=True)
        assert _canonical(after_controls) == _canonical(derived)
        assert _canonical(after_controls_v) == _canonical(derived)
        assert after_controls_v.partial is False

        # fork：event 前缀物理裁切后 cost_data 重建，默认与 verify 等价。
        all_events = list(journal.iter_events())
        cutoff_id = built["assistant_ids"][3]
        cutoff_seq = next(int(ev["seq"]) for ev in all_events
                          if ev["event_id"] == cutoff_id)
        prefix = [ev for ev in all_events if int(ev["seq"]) <= cutoff_seq]
        fork_cost = rebuild_cost_data(
            built["cost_data"], prefix, preserve_cache_on_empty=False,
            include_keepalive=False)
        fork_host = SimpleNamespace(
            context=SimpleNamespace(events=prefix, event_journal=None,
                                    usage_records=lambda: {}),
            cost_tracker=CostTracker.from_dict(
                fork_cost, pricing=PRICING_CACHE),
            components=SimpleNamespace(
                compaction=SimpleNamespace(max_tokens=200_000)),
            loop=SimpleNamespace(capabilities={}), _subagent_mgr=None,
            _model_calls=None, assembly=None, session_id="fork")
        fork_default = CostRuntime(fork_host).cost_report()
        fork_verify = CostRuntime(fork_host).cost_report(verify=True)
        assert fork_default.turn_count == 4
        assert fork_verify.turn_count == 4
        assert fork_default.partial is False and fork_verify.partial is False
        assert _canonical(fork_verify) == _canonical(fork_default)
        assert fork_default.usage.cache_read_tokens == 4 * 600

        # child/keepalive/model_calls 独立 owner：默认/verify 合并口径一致。
        child_usage = Usage(input_tokens=123, output_tokens=45,
                            cache_read_tokens=20, calls=1)
        child_snap = PricingSnapshot.capture(
            PRICING_CACHE, child_usage, at=3000.0, provider="p", model="m",
            source="configured")
        child_entry = CostEntry.from_step(
            child_usage, child_snap, entry_id="child:1",
            owner="subagent:sa-1", turn_id="child-turn",
            event_id="child-evt", step_index=0)
        # 成本独立记账（阶段3）：child entries 由名单 + 子会话 cost_data
        # 派生（owner=subagent:<sid>），不再读取 sys_subagent_result。
        child_cost_data = {
            "total": {"input_tokens": 123, "output_tokens": 45,
                      "cache_read_tokens": 20, "calls": 1},
            "structured": {"entries": [child_entry.to_dict()]},
        }
        host._subagent_mgr = SimpleNamespace(
            _product_subagent_backend=SimpleNamespace(
                roster_entries=lambda _sid: [{"subagent_id": "sa-1",
                                              "status": "completed"}]))
        host.session_mgr = SimpleNamespace(
            load_window=lambda sid: ({"cost_data": child_cost_data}
                                     if sid == "sa-1" else None))
        host._model_calls = SimpleNamespace(cost_lines=lambda: {
            "title": {"input_tokens": 10, "output_tokens": 5,
                      "cache_read_tokens": 2, "calls": 1}})
        ka_usage = Usage(input_tokens=7, output_tokens=3, calls=1)
        host.cost_tracker.add_keepalive(
            ka_usage, at=3500.0,
            pricing_snapshot=_snapshot(ka_usage, 3500.0, PRICING_CACHE))
        extra_default = view.cost_report()
        extra_verify = view.cost_report(verify=True)
        assert extra_default.partial is False and extra_verify.partial is False
        assert _canonical(extra_verify) == _canonical(extra_default)
        for owner in ("main", "subagent:sa-1", "keepalive",
                      "model_calls:title"):
            assert owner in extra_default.by_owner, extra_default.by_owner
        assert extra_default.unpriced_usage == {"entries": 1}
        assert extra_default.by_owner["main"] == derived.by_owner["main"]
        child_turns = view.cost_turns(limit=10, owner="subagent:sa-1")
        assert len(child_turns.items) == 1
        child_row = child_turns.items[0]
        assert child_row.owner == "subagent:sa-1"
        assert child_row.turn_id == "child-turn"
        assert child_row.event_id == "child-evt"
        assert child_row.usage.input_tokens == 123
        assert child_row.usage.output_tokens == 45
        assert child_row.usage.cache_read_tokens == 20
        assert child_row.text
        print("✅ U3：fork/revert/reset/child/keepalive/model_calls/"
              "compaction/cache token 成本口径默认与 verify 等价")
    finally:
        journal.close()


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
        test_cost_report_dto_default_no_full_events_and_turns,
        test_cost_report_ledger_missing_corrupt_diagnostics,
        test_cost_verify_parity_fork_revert_reset_child_compaction_cache,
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
