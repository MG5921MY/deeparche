"""工具执行耗时统一（PLAN-000401）：唯一执行边界 / sys_tool_timing / ToolTiming。

锁定：
- ToolRegistry 在唯一执行边界测量实际 handler/process host（不含 grant/
  lease 建立、线程池排队、审批等待）；
- 同步/并行/后台/process/read_only 工具全部计时，不按 read_only 分叉；
- AgentLoop 为每个实际执行工具写 sys_tool_timing（非 critical），
  未执行（未知工具/审批拒绝/派发前取消）不写；
- sys_tool_end 只承担 side-effect/process 生命周期，不再携带 duration_ms；
- StreamEvent/DisplayEvent 使用统一 duration_ms（不再端到端计时冒充）；
- ToolTiming 纯投影稳定、可重启回放。

运行：python tests/test_tool_timing.py
"""

from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401

from deeparche.core.background import BackgroundRunner  # noqa: E402
from deeparche.core.context import ContextManager  # noqa: E402
from deeparche.core.loop import AgentLoop  # noqa: E402
from deeparche.core.tool_host import ToolHost  # noqa: E402
from deeparche.core.tool_timing import ToolTiming, project_tool_timings  # noqa: E402
from deeparche.core.tools import ToolRegistry  # noqa: E402
from deeparche.core.types import Part, StreamEvent, Turn  # noqa: E402
from deeparche.orch.service.stream import StreamSession  # noqa: E402
from deeparche.orch.transcript import DisplayProjector  # noqa: E402
from deeparche.product.orch.restore import build_restore_plan  # noqa: E402
from deeparche.product.orch.transcript_view import (  # noqa: E402
    TranscriptWindow, messages_from_transcript,
)

_FIX = "deeparche.tests.tool_host_fixture"


def _params() -> dict:
    return {"type": "object", "properties": {}}


class _LLM:
    """按轮次脚本产出：首轮调用给定工具，之后收敛。"""

    def __init__(self, calls: list[dict]) -> None:
        self._calls = list(calls)
        self.turn = 0

    def stream(self, messages, tools=None, capabilities=None):
        self.turn += 1
        if self.turn == 1:
            for call in self._calls:
                yield StreamEvent(type="tool_call", tool_call=dict(call))
            yield StreamEvent(type="done")
            return
        yield StreamEvent(type="text", delta="done")
        yield StreamEvent(type="done", content="done")


def _run_loop(reg: ToolRegistry, calls: list[dict], **kwargs):
    ctx = ContextManager("SYS")
    loop = AgentLoop(llm=_LLM(calls), context=ctx, tools=reg,
                     max_turns=4, **kwargs)
    events = list(loop.run_stream("go"))
    return ctx, events


# ---------------------------------------------------------------
# 1. ToolRegistry：唯一执行边界
# ---------------------------------------------------------------

def test_execute_timing_read_only_and_side_effect():
    """read_only 与 side-effect 工具同样计时；失败也写耗时。"""
    reg = ToolRegistry()

    @reg.register(name="ro_probe", description="ro", parameters=_params(),
                  read_only=True)
    def ro_probe() -> str:
        time.sleep(0.02)
        return "ro"

    @reg.register(name="wr_probe", description="wr", parameters=_params())
    def wr_probe() -> str:
        return "wr"

    @reg.register(name="boom", description="boom", parameters=_params())
    def boom() -> str:
        raise RuntimeError("boom")

    ro_seen: list[int] = []
    assert reg.execute("ro_probe", {}, timing=ro_seen.append) == "ro"
    assert len(ro_seen) == 1 and ro_seen[0] >= 10, ro_seen

    wr_seen: list[int] = []
    assert reg.execute("wr_probe", {}, timing=wr_seen.append) == "wr"
    assert len(wr_seen) == 1 and wr_seen[0] >= 0, wr_seen

    boom_seen: list[int] = []
    try:
        reg.execute("boom", {}, timing=boom_seen.append)
    except RuntimeError as exc:
        assert "boom" in str(exc)
    else:
        raise AssertionError("失败工具必须抛出")
    assert len(boom_seen) == 1 and boom_seen[0] >= 0, boom_seen
    print("✅ ToolRegistry：read_only/side-effect/失败均计时")


def test_execute_timing_excludes_grant_lease():
    """D3：耗时只含 handler——grant/lease 建立不得混入 execution_ms。"""
    reg = ToolRegistry()

    @reg.register(name="quick", description="q", parameters=_params())
    def quick() -> str:
        return "ok"

    create = reg.lease_registry.create
    needle = 0.15

    def slow_create(*args, **kwargs):
        time.sleep(needle)
        return create(*args, **kwargs)

    reg.lease_registry.create = slow_create
    seen: list[int] = []
    t0 = time.perf_counter()
    try:
        assert reg.execute("quick", {}, timing=seen.append) == "ok"
    finally:
        reg.lease_registry.create = create
    end_to_end_ms = int((time.perf_counter() - t0) * 1000)
    assert len(seen) == 1, seen
    assert end_to_end_ms >= int(needle * 1000) - 5, end_to_end_ms
    assert seen[0] + 100 <= end_to_end_ms, (seen, end_to_end_ms)
    print("✅ execution_ms 排除 grant/lease 建立（仅 handler 边界）")


def test_execute_timing_not_called_when_not_executed():
    """未知工具 / 缺必填参数 / 派发前取消：无实际执行 ⇒ 不回调。"""
    reg = ToolRegistry()

    @reg.register(name="req", description="r",
                  parameters={"type": "object", "properties": {
                      "x": {"type": "integer"}}, "required": ["x"]})
    def req(x: int) -> str:
        return str(x)

    unknown: list[int] = []
    try:
        reg.execute("missing", {}, timing=unknown.append)
    except KeyError:
        pass
    else:
        raise AssertionError("未知工具必须 KeyError")
    assert unknown == [], unknown

    missing: list[int] = []
    try:
        reg.execute("req", {}, timing=missing.append)
    except Exception:
        pass
    else:
        raise AssertionError("缺必填参数必须失败")
    assert missing == [], missing

    cancelled: dict[str, int] = {}

    def sink(call_id, name, ms, ro):
        cancelled[call_id] = ms

    res = reg.execute_parallel(
        [{"id": "c1", "name": "req", "arguments": {"x": 1}},
         {"id": "c2", "name": "req", "arguments": {"x": 2}}],
        max_workers=2, cancel_check=lambda: True, timing=sink)
    assert all(r[3] for r in res) and cancelled == {}, (res, cancelled)
    print("✅ 未执行工具不写耗时（未知/缺参/派发前取消）")


def test_execute_parallel_timing_all_calls():
    """并行执行：每个实际调用都有耗时，read_only 标志随工具。"""
    reg = ToolRegistry()

    @reg.register(name="ro", description="ro", parameters=_params(),
                  read_only=True)
    def ro() -> str:
        time.sleep(0.01)
        return "ro"

    @reg.register(name="wr", description="wr", parameters=_params())
    def wr() -> str:
        return "wr"

    seen: dict[str, tuple] = {}

    def sink(call_id, name, ms, read_only):
        seen[call_id] = (name, ms, read_only)

    res = reg.execute_parallel(
        [{"id": "a", "name": "ro", "arguments": {}},
         {"id": "b", "name": "wr", "arguments": {}}],
        max_workers=2, timing=sink)
    assert [r[0] for r in res] == ["a", "b"]
    assert set(seen) == {"a", "b"}, seen
    assert seen["a"][0] == "ro" and seen["a"][2] is True, seen
    assert seen["a"][1] >= 5, seen
    assert seen["b"][0] == "wr" and seen["b"][2] is False, seen
    print("✅ execute_parallel：全部实际调用计时 + read_only 正确")


def test_execute_process_timing():
    """process 工具：ToolHost.run 边界同样计时。"""
    host = ToolHost(cwd=os.getcwd())
    reg = ToolRegistry()
    reg.process_host = host
    reg.add(name="p", description="p", parameters=_params(),
            process_entry=f"{_FIX}:echo")
    seen: list[int] = []
    try:
        out = reg.execute("p", {"value": "x"}, timing=seen.append)
    finally:
        host.close()
    assert isinstance(out, dict) and out["text"] == "echo:x", out
    assert len(seen) == 1 and seen[0] >= 0, seen
    print("✅ process 工具：ToolHost 执行边界计时")


# ---------------------------------------------------------------
# 2. AgentLoop：sys_tool_timing 与 StreamEvent 同源
# ---------------------------------------------------------------

def test_loop_writes_timing_for_every_executed_tool():
    """read_only + side-effect 都有 sys_tool_timing；end 不再带 duration。"""
    reg = ToolRegistry()

    @reg.register(name="look", description="look", parameters=_params(),
                  read_only=True)
    def look() -> str:
        return "looked"

    @reg.register(name="write", description="write", parameters=_params())
    def write() -> str:
        return "wrote"

    ctx, events = _run_loop(reg, [
        {"id": "c1", "name": "look", "arguments": {}},
        {"id": "c2", "name": "write", "arguments": {}},
    ])
    timings = project_tool_timings(ctx.events)
    by_call = {t.call_id: t for t in timings}
    assert set(by_call) == {"c1", "c2"}, timings
    assert by_call["c1"].read_only is True
    assert by_call["c2"].read_only is False
    assert by_call["c1"].duration_ms >= 0
    assert by_call["c2"].duration_ms >= 0

    results = {e.tool_call_id: e for e in events if e.type == "tool_result"}
    assert results["c1"].duration_ms == by_call["c1"].duration_ms
    assert results["c2"].duration_ms == by_call["c2"].duration_ms

    ends = [e for e in ctx.events if e.kind == "sys_tool_end"]
    assert len(ends) == 1 and ends[0].payload["call_id"] == "c2", ends
    assert "duration_ms" not in ends[0].payload, ends[0].payload

    # D2：sys_tool_timing 必须先于 critical tool_result turn（借用其 fsync）。
    def _result_idx(cid: str) -> int:
        for i, ev in enumerate(ctx.events):
            if ev.kind != "turn":
                continue
            turn = ev.payload.get("turn") or {}
            parts = turn.get("parts") or []
            if turn.get("role") == "tool" and parts and \
                    parts[0].get("tool_call_id") == cid:
                return i
        raise AssertionError(f"缺少 tool_result turn: {cid}")

    for cid in ("c1", "c2"):
        timing_idx = next(
            i for i, ev in enumerate(ctx.events)
            if ev.kind == "sys_tool_timing"
            and ev.payload.get("call_id") == cid)
        assert timing_idx < _result_idx(cid), (cid, timing_idx)
    print("✅ AgentLoop：所有实际执行工具写 sys_tool_timing；end 无 duration")


def test_loop_not_executed_has_null_duration():
    """审批拒绝/未知工具：无 sys_tool_timing；tool_result.duration_ms=None。"""
    reg = ToolRegistry()

    @reg.register(name="danger", description="d", parameters=_params())
    def danger() -> str:
        return "should-not-run"

    def deny_checker(name, resources):
        return ("deny", "blocked") if name == "danger" else ("allow", "")

    ctx, events = _run_loop(reg, [
        {"id": "c1", "name": "danger", "arguments": {}},
        {"id": "c2", "name": "unknown", "arguments": {}},
    ], safety_checker=deny_checker)
    assert project_tool_timings(ctx.events) == []
    results = {e.tool_call_id: e for e in events if e.type == "tool_result"}
    assert set(results) == {"c1", "c2"}, results
    assert results["c1"].duration_ms is None
    assert results["c2"].duration_ms is None
    print("✅ 未执行工具：无 sys_tool_timing，duration_ms=None")


def test_loop_background_timing():
    """后台工具：完成后写 sys_tool_timing；占位结果 duration_ms=None。"""
    reg = ToolRegistry()

    @reg.register(name="bg", description="bg", parameters=_params(),
                  background=True)
    def bg() -> str:
        time.sleep(0.05)
        return "bg-done"

    runner = BackgroundRunner()
    ctx, events = _run_loop(reg, [
        {"id": "c1", "name": "bg", "arguments": {}},
    ], background_runner=runner)
    timings = project_tool_timings(ctx.events)
    assert len(timings) == 1 and timings[0].call_id == "c1", timings
    assert timings[0].duration_ms >= 20, timings
    placeholder = [e for e in events if e.type == "tool_result"
                   and "<background_task" in (e.tool_result or "")]
    assert len(placeholder) == 1 and placeholder[0].duration_ms is None
    ends = [e for e in ctx.events if e.kind == "sys_tool_end"
            and e.payload.get("call_id") == "c1"]
    assert len(ends) == 1 and "duration_ms" not in ends[0].payload
    print("✅ 后台工具：完成路径写 sys_tool_timing；占位结果无耗时")


def test_loop_process_timing():
    """process 工具经 AgentLoop：sys_tool_timing 与结果同源。"""
    host = ToolHost(cwd=os.getcwd())
    reg = ToolRegistry()
    reg.process_host = host
    reg.add(name="p", description="p", parameters=_params(),
            process_entry=f"{_FIX}:echo")
    try:
        ctx, events = _run_loop(reg, [
            {"id": "c1", "name": "p", "arguments": {"value": "v"}},
        ])
    finally:
        host.close()
    timings = project_tool_timings(ctx.events)
    assert len(timings) == 1 and timings[0].call_id == "c1", timings
    assert timings[0].read_only is False
    result = [e for e in events if e.type == "tool_result"][0]
    assert result.duration_ms == timings[0].duration_ms
    print("✅ process 工具：AgentLoop 统一计时")


# ---------------------------------------------------------------
# 3. ToolTiming 投影 / 重启回放
# ---------------------------------------------------------------

def test_projection_and_restart_replay():
    """EventLog 回放：sys_tool_timing 纯投影稳定（旧会话无事件 ⇒ 空）。"""
    from deeparche.orch.event_journal import EventJournal
    root = Path(tempfile.mkdtemp(prefix="tool_timing_")) / "sessions"
    ctx = ContextManager("SYS")
    journal = EventJournal(root, "s1")
    ctx.attach_event_journal(journal)
    ctx.ensure_epoch("SYS", [])
    ctx.add_user("u")
    ctx.add_assistant(Turn(role="assistant", parts=[Part(
        type="tool_call", tool_call_id="c1", tool_name="echo",
        tool_arguments={})]))
    ctx.append_control("sys_tool_timing", {
        "call_id": "c1", "tool_name": "echo",
        "duration_ms": 12, "read_only": False,
    }, critical=False)
    ctx.add_tool_result("c1", "echo", "r")
    ctx.flush_event_journal()
    journal.close()

    window = TranscriptWindow(EventJournal(root, "s1", read_only=True),
                              page_events=16, max_cached_pages=2)
    page = window.tail()
    assert page is not None
    assert page.tool_timings == [{
        "call_id": "c1", "tool_name": "echo",
        "duration_ms": 12, "read_only": False,
    }], page.tool_timings
    assert page.to_dict()["tool_timings"] == page.tool_timings

    timings = project_tool_timings(page.records)
    assert timings == [], "展示记录不重复携带耗时（单一事件源）"

    # 旧会话（无 sys_tool_timing）：空投影——不补造、不迁移。
    empty = project_tool_timings([])
    assert empty == []
    assert isinstance(ToolTiming("c", "t", 0, True), ToolTiming)
    print("✅ ToolTiming：回放投影稳定；旧会话无事件 ⇒ 空")


def test_projection_skips_malformed_and_duplicates():
    """投影只认当前契约 payload；坏值/重复 call_id 不产出。"""
    rows = [
        {"kind": "sys_tool_timing", "payload": {
            "call_id": "c1", "tool_name": "a", "duration_ms": 3,
            "read_only": True}},
        {"kind": "sys_tool_timing", "payload": {
            "call_id": "c1", "tool_name": "a", "duration_ms": 99,
            "read_only": True}},
        {"kind": "sys_tool_timing", "payload": {
            "call_id": "c2", "tool_name": "b", "duration_ms": -1,
            "read_only": False}},
        {"kind": "turn", "payload": {}},
    ]
    timings = project_tool_timings(rows)
    assert [t.call_id for t in timings] == ["c1"], timings
    assert timings[0].duration_ms == 3
    print("✅ ToolTiming 投影：坏值/重复不产出")


# ---------------------------------------------------------------
# 4. CLI 展示：统一 duration_ms
# ---------------------------------------------------------------

def test_stream_session_uses_unified_duration():
    """StreamSession 只透传 AgentLoop duration_ms，不做端到端计时。"""
    class FakeLoop:
        def run_stream(self, user_input, media_parts=None):
            yield StreamEvent(type="tool_call", tool_name="t",
                              tool_arguments={}, tool_call_id="c1")
            yield StreamEvent(type="tool_result", tool_name="t",
                              tool_call_id="c1", tool_result="r",
                              tool_status="ok", duration_ms=42)

    ss = StreamSession(FakeLoop(), "hi")
    evs = list(ss)
    result = [e for e in evs if e.type == "tool_result"][0]
    assert result.duration_ms == 42, result
    assert not hasattr(result, "elapsed"), "旧端到端 elapsed 必须移除"
    print("✅ CLI StreamSession：统一 duration_ms（无端到端 timer）")


def test_resume_render_uses_persisted_tool_timing():
    """resume 的 messages/CLI 重放必须带上 sys_tool_timing 的 duration。"""
    reg = ToolRegistry()

    @reg.register(name="look", description="look", parameters=_params(),
                  read_only=True)
    def look() -> str:
        return "looked"

    ctx, _events = _run_loop(
        reg, [{"id": "c1", "name": "look", "arguments": {}}])
    records = DisplayProjector.project(ctx.events)
    timing = {t.call_id: t.duration_ms
              for t in project_tool_timings(ctx.events)}
    assert timing.get("c1") is not None, timing

    msgs = messages_from_transcript(records, tool_timings=timing)
    tool_msgs = [m for m in msgs if m.get("role") == "tool"]
    assert tool_msgs and tool_msgs[0].get("duration_ms") == timing["c1"], msgs

    plan = build_restore_plan(
        {"transcript": records, "events": ctx.events, "checkpoint": {}},
        session_id="resume-probe",
        presets=None, default_preset=None, prompts_cfg={},
    )
    restore_tool = [m for m in plan.messages if m.get("role") == "tool"]
    assert restore_tool and restore_tool[0].get("duration_ms") == timing["c1"], \
        plan.messages
    print("✅ resume messages 携带持久化工具耗时")


if __name__ == "__main__":
    setup_stdout()
    tests = [
        test_execute_timing_read_only_and_side_effect,
        test_execute_timing_excludes_grant_lease,
        test_execute_timing_not_called_when_not_executed,
        test_execute_parallel_timing_all_calls,
        test_execute_process_timing,
        test_loop_writes_timing_for_every_executed_tool,
        test_loop_not_executed_has_null_duration,
        test_loop_background_timing,
        test_loop_process_timing,
        test_projection_and_restart_replay,
        test_projection_skips_malformed_and_duplicates,
        test_stream_session_uses_unified_duration,
        test_resume_render_uses_persisted_tool_timing,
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
        print(f"\n工具耗时统一: {len(tests) - failed}/{len(tests)} 通过，"
              f"{failed} 失败")
        sys.exit(1)
    print(f"\n工具耗时统一全部通过 ✅（{len(tests)} 项）")
