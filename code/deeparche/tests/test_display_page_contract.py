"""Phase 2 展示页契约（纯投影；OUT-000342 / PLAN-000277）。

锁定：
- 全量 `DisplayProjector.project()` 与分页按序拼接**逐条一致**；
- 页边界按完整回合（assistant(tool_calls) 与 tool result 不拆）；
- reset/revert/undo、reclaim/text_revision/turn_meta 跨页仍生效；
- 缺失目标 fail-visible（不静默丢）。

运行：python tests/test_display_page_contract.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401

from deeparche.core.context import ContextManager  # noqa: E402
from deeparche.core.types import Part, Turn  # noqa: E402
from deeparche.orch.transcript import (  # noqa: E402
    DisplayPageBase, DisplayProjector, is_page_boundary)


def _sig(records) -> list[str]:
    """记录签名（JSON 规范化——冻结 payload tuple 与 journal dict 等价）。"""
    return [json.dumps(r.to_dict(), ensure_ascii=False, sort_keys=True)
            for r in records]


def _new_ctx() -> ContextManager:
    ctx = ContextManager("SYS")
    ctx.ensure_epoch("SYS", [])
    return ctx


def _turn_events(ctx: ContextManager) -> list[dict]:
    return [e.to_dict() for e in ctx.events]


def _page_chunks(events: list[dict]) -> list[list[dict]]:
    """按展示页边界切分（测试用最细粒度：每个边界一条新页）。"""
    pages: list[list[dict]] = []
    current: list[dict] = []
    for ev in events:
        if current and is_page_boundary(ev):
            pages.append(current)
            current = []
        current.append(ev)
    if current:
        pages.append(current)
    return pages


def _project_chunks(ctx: ContextManager, events: list[dict]):
    base = DisplayProjector.extend_page_base(
        DisplayProjector.empty_page_base(), events)
    out = []
    for page in _page_chunks(events):
        out.extend(DisplayProjector.project_page(
            page, base, start_seq=int(page[0]["seq"])))
    return out, base


def _add_pair(ctx: ContextManager, user: str, assistant: str) -> None:
    ctx.add_user(user)
    ctx.add_assistant(Turn(role="assistant", parts=[
        Part(type="text", text=assistant)]))


def test_full_vs_paged_equivalence():
    """全量输出 == 分页按序拼接输出（普通回合 + tool 批次 + 控制记录）。"""
    ctx = _new_ctx()
    _add_pair(ctx, "u1", "a1")
    ctx.add_user("u2")
    ctx.add_assistant(Turn(role="assistant", parts=[Part(
        type="tool_call", tool_call_id="tc1", tool_name="echo",
        tool_arguments={"x": 1})]))
    ctx.add_tool_result("tc1", "echo", "r1")
    ctx.add_assistant(Turn(role="assistant", parts=[
        Part(type="text", text="a2")]))
    ctx.append_control("sys_command", {"direction": "input", "text": "/demo",
                                       "call_id": "c1"}, critical=True)
    events = _turn_events(ctx)
    full = DisplayProjector.project(ctx.events)
    paged, base = _project_chunks(ctx, events)
    assert isinstance(base, DisplayPageBase)
    assert _sig(paged) == _sig(full), (
        [s[:80] for s in _sig(paged)], [s[:80] for s in _sig(full)])
    assert len(paged) == len(full) > 0
    print("✅ 全量 vs 分页按序拼接逐条一致")


def test_tool_batch_not_split():
    """assistant(tool_calls) 与 tool result 必须落在同一页。"""
    ctx = _new_ctx()
    _add_pair(ctx, "u1", "a1")
    ctx.add_user("u2")
    call = ctx.add_assistant(Turn(role="assistant", parts=[Part(
        type="tool_call", tool_call_id="tc1", tool_name="echo",
        tool_arguments={})]))
    ctx.add_tool_result("tc1", "echo", "r1")
    ctx.flush_pending_notices()
    events = _turn_events(ctx)
    result_ids = [e["event_id"] for e in events
                  if e["kind"] == "turn"
                  and (e.get("payload") or {}).get("turn", {}).get(
                      "role") == "tool"]
    assert result_ids, "缺少 tool result 事件"
    for page in _page_chunks(events):
        ids = {e["event_id"] for e in page}
        if call.event_id in ids:
            assert all(rid in ids for rid in result_ids), (
                "tool 批次被拆散", [e["event_id"] for e in page])
    assert call.event_id and result_ids
    print("✅ tool_call/tool_result 不跨页拆")


def test_reset_revert_undo_cross_page():
    """reset/revert/undo 事件在后续页时，前页 visible/存在性仍与全量一致。"""
    ctx = _new_ctx()
    _add_pair(ctx, "u1", "a1")
    _add_pair(ctx, "u2", "a2")
    _add_pair(ctx, "u3", "a3")
    ctx.apply_revert(ctx.turns[0].event_id)       # 回退到 u1
    _add_pair(ctx, "u4", "a4")
    ctx.apply_revert(ctx.turns[-1].event_id)      # undo 到 u4（向前移动切点）
    _add_pair(ctx, "u5", "a5")
    ctx.reset_with_turns([])                      # reset 移除此前非控制记录
    _add_pair(ctx, "u6", "a6")
    events = _turn_events(ctx)
    full = DisplayProjector.project(ctx.events)
    paged, _base = _project_chunks(ctx, events)
    assert _sig(paged) == _sig(full)
    # reset 前非控制记录不得重新显示为当前分支。
    pages = _page_chunks(events)
    reset_page = next(i for i, p in enumerate(pages)
                      if any(e["kind"] == "sys_reset" for e in p))
    before_reset_ids = {e["event_id"] for p in pages[:reset_page] for e in p}
    for rec in paged:
        if rec.event_id in before_reset_ids and rec.role != "control":
            assert not rec.visible, rec
    print("✅ reset/revert/undo 跨页：存在性与 visible 与全量一致")


def test_overlays_cross_page():
    """reclaim/text_revision/turn_meta 目标在旧页、事件在尾页仍生效。"""
    ctx = _new_ctx()
    _add_pair(ctx, "u1", "a1")
    ctx.set_assistant_text("a1-revised")          # text_revision 目标在旧页
    _add_pair(ctx, "u2", "a2")
    _add_pair(ctx, "u3", "a3")
    _add_pair(ctx, "u4", "a4")
    u1 = ctx.events[1].event_id                  # 首个 user turn（epoch 之后）
    ctx.append_control("sys_reclaim", {
        "target_event_ids": [u1], "note": " [reclaimed]",
    }, critical=True)
    ctx.append_control("sys_turn_meta", {
        "target_event_id": u1, "duration_ms": 42,
        "ui_ts": "2026-11-19T00:00:00Z",
    }, critical=True)
    events = _turn_events(ctx)
    full = DisplayProjector.project(ctx.events)
    paged, _base = _project_chunks(ctx, events)
    assert _sig(paged) == _sig(full)
    by_id = {r.event_id: r for r in paged}
    assert by_id[u1].payload["meta"]["duration_ms"] == 42, by_id[u1].payload
    assert "[reclaimed]" in json.dumps(by_id[u1].payload, ensure_ascii=False)
    revised = [r for r in paged
               if r.role == "assistant" and "a1-revised" in
               json.dumps(r.payload, ensure_ascii=False)]
    assert revised, "text_revision 未跨页生效"
    print("✅ reclaim/text_revision/turn_meta 跨页目标生效")


def test_missing_targets_fail_visible():
    """revert/overlay/view_head 目标不存在 ⇒ ValueError（不静默丢）。"""
    ctx = _new_ctx()
    _add_pair(ctx, "u1", "a1")
    ctx.append_control("sys_turn_meta", {
        "target_event_id": "evt-missing", "duration_ms": 1,
    }, critical=True)
    events = _turn_events(ctx)
    try:
        DisplayProjector.extend_page_base(
            DisplayProjector.empty_page_base(), events)
    except ValueError as exc:
        assert "evt-missing" in str(exc), exc
    else:
        raise AssertionError("缺失 overlay 目标未 fail-visible")

    ctx2 = _new_ctx()
    _add_pair(ctx2, "u1", "a1")
    # B3：sys_branch 自身承载 target；用 raw 事件验证投影/页基线在目标
    # 缺失时 fail-visible（ContextManager.apply_branch_revert 会先拒绝）。
    ctx2.append_control("sys_branch", {
        "branch_id": "branch-missing", "target_event_id": "evt-missing",
        "target_seq": 1, "source_window_id": None,
        "branch_head_event_id": None, "reason": "revert",
    }, critical=True)
    try:
        DisplayProjector.project(ctx2.events)
    except ValueError as exc:
        assert "evt-missing" in str(exc), exc
    else:
        raise AssertionError("缺失 revert 目标未 fail-visible")
    try:
        DisplayProjector.extend_page_base(
            DisplayProjector.empty_page_base(), _turn_events(ctx2))
    except ValueError as exc:
        assert "evt-missing" in str(exc), exc
    else:
        raise AssertionError("页基线缺失 revert 目标未 fail-visible")

    ctx3 = _new_ctx()
    _add_pair(ctx3, "u1", "a1")
    events3 = _turn_events(ctx3)
    base = DisplayProjector.extend_page_base(
        DisplayProjector.empty_page_base(), events3)
    try:
        DisplayProjector.project_page(
            events3, base, start_seq=1, view_head="evt-missing")
    except ValueError as exc:
        assert "view_head" in str(exc), exc
    else:
        raise AssertionError("未知 view_head 未 fail-visible")
    print("✅ 缺失目标 fail-visible（revert/overlay/view_head）")


def test_boundary_predicate():
    """页边界只认完整回合开始：user/notice/compaction。

    控制/状态事件（approval/command/internal/reset/revert/reclaim/
    turn_meta/text_revision）与 assistant/tool turn 都不是页起点。
    """
    ctx = _new_ctx()
    u1 = ctx.add_user("u1")
    assistant = ctx.add_assistant(Turn(role="assistant", parts=[Part(
        type="text", text="a1")]))
    ctx.add_user("u2")
    ctx.add_assistant(Turn(role="assistant", parts=[Part(
        type="tool_call", tool_call_id="tc1", tool_name="t",
        tool_arguments={})]))
    ctx.add_tool_result("tc1", "t", "r")
    ctx.inject("notice")
    ctx.append_control(
        "sys_command", {"direction": "input", "text": "/x"}, critical=True)
    ctx.append_control(
        "sys_internal", {"kind": "cost", "text": "¥0"}, critical=False)
    ctx.append_control("sys_approval", {
        "request_id": "apr-1", "tool_name": "t", "status": "requested",
        "args_hash": "a" * 64, "requester": "main", "reason": "x",
    }, critical=True)
    ctx.append_control("sys_turn_meta", {
        "target_event_id": u1.event_id, "duration_ms": 1}, critical=True)
    ctx.append_control("sys_reclaim", {
        "target_event_ids": [u1.event_id], "note": " [reclaimed]"},
        critical=True)
    ctx.set_assistant_text("a1-revised")
    ctx.apply_revert(u1.event_id)
    ctx.reset_with_turns([])
    events = _turn_events(ctx)

    comp_ctx = _new_ctx()
    comp_ctx.add_user("c1")
    comp_ctx.add_assistant(Turn(role="assistant", parts=[
        Part(type="text", text="ca1")]))
    comp_ctx.apply_compaction({
        "summary": "SUM", "source": "model", "index": 1,
        "tail_start_id": comp_ctx.turns[-1].event_id,
        "pinned_ids": [], "prefix_ids": []})
    comp_events = _turn_events(comp_ctx)

    user_ev = [e for e in events if (e.get("payload") or {}).get(
        "turn", {}).get("role") == "user"]
    tool_ev = [e for e in events if (e.get("payload") or {}).get(
        "turn", {}).get("role") == "tool"]
    asst_ev = [e for e in events if (e.get("payload") or {}).get(
        "turn", {}).get("role") == "assistant"]
    notice_ev = [e for e in events if e["kind"] == "sys_notice"]
    compaction_ev = [e for e in comp_events if e["kind"] == "sys_compaction"]
    assert user_ev and tool_ev and asst_ev and notice_ev and compaction_ev
    assert all(is_page_boundary(e) for e in user_ev)
    assert all(is_page_boundary(e) for e in notice_ev)
    assert all(is_page_boundary(e) for e in compaction_ev)
    for ev in tool_ev + asst_ev:
        assert not is_page_boundary(ev), ev
    for kind in ("sys_command", "sys_internal", "sys_approval",
                 "sys_turn_meta", "sys_reclaim", "text_revision",
                 "sys_reset", "sys_branch"):
        matched = [e for e in events if e["kind"] == kind]
        assert matched, f"缺少 {kind} 事件"
        assert not any(is_page_boundary(e) for e in matched), kind
    assert assistant.event_id == asst_ev[0]["event_id"]
    print("✅ 页边界谓词：只认 user/notice/compaction；控制/状态不是边界")


def test_approval_in_tool_batch_same_page():
    """approval 在 tool 批次中间：不切页，tool_call 与 tool result 同页。"""
    ctx = _new_ctx()
    _add_pair(ctx, "u1", "a1")
    ctx.add_user("u2")
    call = ctx.add_assistant(Turn(role="assistant", parts=[Part(
        type="tool_call", tool_call_id="tc1", tool_name="echo",
        tool_arguments={})]))
    requested = ctx.append_control("sys_approval", {
        "request_id": "apr-2", "tool_name": "echo", "status": "requested",
        "args_hash": "b" * 64, "requester": "main", "reason": "x",
    }, critical=True)
    approved = ctx.append_control("sys_approval", {
        "request_id": "apr-2", "tool_name": "echo", "status": "approved",
        "decision": "approve", "decider": "user", "args_hash": "b" * 64,
        "requester": "main", "reason": "x",
    }, critical=True)
    ctx.add_tool_result("tc1", "echo", "r1")
    ctx.add_assistant(Turn(role="assistant", parts=[
        Part(type="text", text="a2")]))
    events = _turn_events(ctx)
    pages = _page_chunks(events)
    batch_page = next(p for p in pages
                      if call.event_id in {e["event_id"] for e in p})
    ids = {e["event_id"] for e in batch_page}
    tool_ids = {e["event_id"] for e in events
                if (e.get("payload") or {}).get("turn", {}).get(
                    "role") == "tool"}
    assert tool_ids and tool_ids <= ids, "tool result 被拆出批次页"
    assert requested.event_id in ids and approved.event_id in ids, (
        "approval 把 tool 批次拆页")
    assert is_page_boundary(batch_page[0]) and (
        (batch_page[0].get("payload") or {}).get("turn", {}).get(
            "role") == "user"), "批次页起点不是 user turn"
    print("✅ approval 在 tool 批次中间：同页且批次页从 user 开始")


def test_command_visibility_filter_keeps_canonical_projection():
    """产品展示过滤不修改 DisplayProjector/visible/事件坐标。"""
    from deeparche.product.orch.command_visibility import (
        CommandVisibilityPolicy)
    from deeparche.product.orch.transcript_view import filter_display_records

    ctx = _new_ctx()
    _add_pair(ctx, "u1", "a1")
    ctx.append_control("sys_command", {
        "direction": "input", "command": "/diff",
        "text": "/diff", "call_id": "c1"}, critical=True)
    ctx.append_control("sys_command", {
        "direction": "output", "command": "/diff",
        "text": "diff out", "call_id": "c1"}, critical=True)
    events = _turn_events(ctx)
    full_before = _sig(DisplayProjector.project(ctx.events))
    records = DisplayProjector.project(ctx.events)
    commands = [r for r in records if r.kind == "sys_command"]
    assert len(commands) == 2 and all(r.visible for r in commands)

    filtered = filter_display_records(
        records, CommandVisibilityPolicy(overrides={"/diff": "none"}))
    assert not any(r.kind == "sys_command" for r in filtered)
    # 原 records / 事件 / 投影字节均未改变。
    assert _sig(records) == full_before
    assert _sig(DisplayProjector.project(ctx.events)) == full_before
    assert _turn_events(ctx) == events
    print("✅ 命令可见性过滤：canonical records/visible/事件坐标不变")


def test_display_page_size_stays_in_product_runtime():
    """A4：event_page_size 只属于 ProductRuntime 展示面。

    orch 的模型窗口（load_window）与子代理 tail 不得读取 display 配置；
    这里是源码契约守卫（不改读取实现）。
    """
    root = Path(__file__).parent.parent
    session_src = (root / "orch" / "session.py").read_text(encoding="utf-8")
    subagent_src = (root / "orch" / "subagent.py").read_text(encoding="utf-8")
    runtime_src = (root / "product" / "api" / "runtime.py").read_text(
        encoding="utf-8")
    assert "event_page_size" not in session_src, \
        "load_window 模型窗口不得读取 display.event_page_size"
    assert "event_page_size" not in subagent_src, \
        "subagent tail 不得读取 display.event_page_size"
    assert "event_page_size" in runtime_src, \
        "ProductRuntime 展示面应拥有 display.event_page_size"
    print("✅ A4：event_page_size 仅 ProductRuntime；load_window/subagent 不读取")


if __name__ == "__main__":
    setup_stdout()
    tests = [
        test_full_vs_paged_equivalence,
        test_tool_batch_not_split,
        test_reset_revert_undo_cross_page,
        test_overlays_cross_page,
        test_missing_targets_fail_visible,
        test_boundary_predicate,
        test_approval_in_tool_batch_same_page,
        test_command_visibility_filter_keeps_canonical_projection,
        test_display_page_size_stays_in_product_runtime,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            failed += 1
            import traceback
            print(f"❌ {fn.__name__}: {exc}")
            traceback.print_exc()
    if failed:
        print(f"\n展示页契约: {len(tests) - failed}/{len(tests)} 通过，"
              f"{failed} 失败")
        sys.exit(1)
    print(f"\n展示页契约全部通过 ✅（{len(tests)} 项）")
