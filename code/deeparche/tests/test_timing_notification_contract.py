#!/usr/bin/env python3
"""计时与内部操作通知契约冻结（PLAN-000454 T0 / OUT-000736）。

T0 只锁定契约与测试，不改行为：
- CONTRACT.md 追加章节覆盖 DEC-000142 D1-D5；
- 顶层 sys_turn_meta.duration_ms=wall、generation_ms=usage.elapsed 保持 canonical；
  timing（若已存在）不得含 total_ms/generation_ms 双源，steps[] 只含 timing；
- 未触发的 compaction check 脉冲不得产生 sys_internal compaction start；
- sys_internal kind=compaction 已登记；queue enqueued_at 保留给展示，
  enqueued_mono/time.monotonic() 契约已冻结（T4 接线）。

运行：python tests/test_timing_notification_contract.py
"""

from __future__ import annotations

import sys
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401

from deeparche.core.context import ContextManager  # noqa: E402
from deeparche.core.loop import AgentLoop  # noqa: E402
from deeparche.core.tools import ToolRegistry  # noqa: E402
from deeparche.core.types import Part, StreamEvent, Turn, Usage  # noqa: E402
from deeparche.orch.turn import run_turn  # noqa: E402
from deeparche.product.orch.roles import INTERNAL_KINDS  # noqa: E402

_CONTRACT = code_dir / "deeparche" / "CONTRACT.md"
_QUEUE_SRC = code_dir / "deeparche" / "product" / "orch" / "input_queue.py"
_SECTION = (
    "## 计时与内部操作通知契约（追加：PLAN-000454 T0 / "
    "OUT-000736——2026-12-16）"
)


def _read(path: Path) -> str:
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def _contract_section() -> str:
    doc = _read(_CONTRACT)
    idx = doc.find(_SECTION)
    assert idx >= 0, "CONTRACT.md 缺少 PLAN-000454 T0 追加章节"
    return doc[idx:]


def test_contract_section_covers_d1_d5():
    """D1-D5 的字段/状态/时钟/单一来源必须写入契约（文档即冻结面）。"""
    seg = _contract_section()
    required = {
        "duration canonical": "sys_turn_meta.duration_ms = run_turn wall",
        "generation canonical":
            "sys_turn_meta.generation_ms = assistant usage.elapsed",
        "timing total forbidden": "不新增 timing.total_ms",
        "timing generation forbidden": "不新增 timing.generation_ms",
        "queue_wait": "queue_wait_ms",
        "tool_total": "tool_total_ms",
        "approval_wait": "approval_wait_ms",
        "compaction_ms": "compaction_ms",
        "steps": "steps[]",
        "step index": "step_index",
        "step tool": "tool_ms",
        "step usage source": "step_usages",
        "step ready source": "step_ready",
        "queue monotonic field": "enqueued_mono",
        "queue monotonic clock": "time.monotonic()",
        "finalize owned by Loop": "最终化归 Loop",
        "apply boundary": "context.apply_compaction",
        "durable compaction": "sys_compaction",
        "projection boundary": "projection",
        "check pulse": "check 脉冲",
        "check is not actual start": "不是 actual start",
        "context changed": "context_changed",
        "summary event id": "summary_event_id",
        "operation id": "operation_id",
        "phase": "phase",
        "source": "source",
        "status": "status",
        "running": '"running"',
        "succeeded": '"succeeded"',
        "failed": '"failed"',
        "cancelled": '"cancelled"',
        "interrupted": '"interrupted"',
        "stage summary": '"summary"',
        "stage apply": '"apply"',
        "stage persist": '"persist"',
        "stage projection": '"projection"',
        "no system_notice": "system_notice",
    }
    missing = [f"{name}（{needle!r}）"
               for name, needle in required.items() if needle not in seg]
    assert not missing, f"CONTRACT T0 章节缺契约字段/语义: {missing}"
    print(f"✅ 契约章节覆盖 D1-D5（{len(required)} 项关键字段/语义）")


def test_turn_meta_top_level_canonical_and_no_timing_duplicate():
    """顶层 duration_ms/generation_ms 是唯一总耗时/生成耗时；timing 不得复制。"""
    ctx = ContextManager("SYS")
    holder = {}

    def consume(loop, user_input, media_parts, subagent_mgr,
                cost_tracker, messages_log):
        ctx.add_user(user_input)
        usage = Usage(input_tokens=5, output_tokens=3, calls=1, elapsed=0.25)
        ev = ctx.add_assistant(
            Turn(role="assistant", parts=[Part(type="text", text="ok")]),
            usage=usage, step_usages=[usage], context_window=None)
        holder["eid"] = ev.event_id
        return ("ok", [], "", {})

    class _Store:
        sessions_dir = None

        def __init__(self):
            self.saved = []

        def save_index(self, session_id, **kwargs):
            self.saved.append(session_id)

    result = run_turn(
        loop=SimpleNamespace(last_abort_reason=None),
        user_input="hi", messages_log=[],
        session=SimpleNamespace(checkpoint={}, system_message="SYS"),
        session_mgr=_Store(), current_session_id="sid-t0-contract",
        components=SimpleNamespace(), cost_tracker=None,
        args=SimpleNamespace(), consume=consume, context=ctx,
        user_ts="2026-12-16T00:00:00Z")
    metas = [e for e in ctx.events if e.kind == "sys_turn_meta"]
    meta = next(m.payload for m in metas
                if m.payload.get("target_event_id") == holder["eid"])
    assert isinstance(meta.get("duration_ms"), int), meta
    assert meta["duration_ms"] >= 0, meta
    assert meta.get("generation_ms") == 250, meta
    assert result.display_meta["duration_ms"] == meta["duration_ms"], meta
    assert result.display_meta["generation_ms"] == meta["generation_ms"], meta

    timing = meta.get("timing")
    if timing is not None:
        assert isinstance(timing, Mapping), timing
        assert "total_ms" not in timing, \
            "timing.total_ms 禁止（顶层 duration_ms 是唯一总耗时）"
        assert "generation_ms" not in timing, \
            "timing.generation_ms 禁止（顶层 generation_ms 是唯一生成耗时）"
        steps = timing.get("steps")
        if steps is not None:
            allowed = {"step_index", "generation_ms", "tool_ms"}
            for step in steps:
                extra = set(step) - allowed
                assert not extra, f"steps[] 只承载 timing，发现复制字段: {extra}"
    print("✅ sys_turn_meta：顶层 canonical；timing/steps 无双源/复制字段")


class _NoopCompaction:
    """无实计/未越阈的压缩策略：只触发 check 脉冲，不实际压缩。"""

    max_tokens = 1000
    soft_exceeded = False
    stuck_reason = ""
    last_compaction: dict = {}
    prefix_provider = None

    def maybe_compact(self, turns):
        return None


class _TextLLM:
    def stream(self, messages, tools=None, capabilities=None):
        yield StreamEvent(type="text", delta="ok")
        yield StreamEvent(type="done", content="ok")


def test_check_pulse_is_not_durable_actual_start():
    """D4：check 脉冲存在，但结构未触发时不得落 sys_internal start/end。"""
    ctx = ContextManager("SYS")
    loop = AgentLoop(llm=_TextLLM(), context=ctx, tools=ToolRegistry(),
                     compaction=_NoopCompaction(), max_turns=2)
    events = list(loop.run_stream("go"))
    pulses = [e for e in events if e.type == "compaction"]
    assert all(p.delta in ("start", "end") for p in pulses), pulses
    internal = [e for e in ctx.events if e.kind == "sys_internal"]
    assert not internal, "check 脉冲不得落 sys_internal actual start/end"
    print(f"✅ check 脉冲（{len(pulses)} 个）未冒充 actual start"
          "（无 sys_internal 落盘）")


def test_internal_compaction_kind_registered():
    """T5 接线点：sys_internal 的 compaction kind 已登记。"""
    assert "compaction" in INTERNAL_KINDS, INTERNAL_KINDS
    print("✅ INTERNAL_KINDS 已登记 compaction")


def test_queue_wall_retained_and_monotonic_contract_documented():
    """D5：enqueued_at 保留展示；enqueued_mono/time.monotonic() 契约冻结。"""
    src = _read(_QUEUE_SRC)
    assert "enqueued_at: float = field(default_factory=time.time)" in src, \
        "enqueued_at（wall）必须保留供展示/审计"
    seg = _contract_section()
    assert "enqueued_mono" in seg and "time.monotonic()" in seg, \
        "queue_wait 必须冻结 enqueued_mono/time.monotonic()"
    print("✅ queue：enqueued_at 保留；enqueued_mono 单调时钟契约已冻结")


def test_no_total_ms_second_source_in_platform_source():
    """D2：平台源码不得出现第二总耗时字段 total_ms。"""
    roots = [
        code_dir / "deeparche" / "core",
        code_dir / "deeparche" / "orch",
        code_dir / "deeparche" / "product",
    ]
    hits = []
    for root in roots:
        for path in root.rglob("*.py"):
            text = _read(path)
            if '"total_ms"' in text or "'total_ms'" in text:
                hits.append(str(path.relative_to(code_dir)))
    assert not hits, f"发现 timing.total_ms 第二来源: {hits}"
    print("✅ 平台源码无 total_ms 第二总耗时字段")


if __name__ == "__main__":
    setup_stdout()
    tests = [
        test_contract_section_covers_d1_d5,
        test_turn_meta_top_level_canonical_and_no_timing_duplicate,
        test_check_pulse_is_not_durable_actual_start,
        test_internal_compaction_kind_registered,
        test_queue_wall_retained_and_monotonic_contract_documented,
        test_no_total_ms_second_source_in_platform_source,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    print()
    if failed:
        print(f"计时/通知契约测试: {len(tests) - failed}/{len(tests)} 通过，"
              f"{failed} 失败 ❌")
        sys.exit(1)
    print(f"计时/通知契约测试全部通过 ✅（{len(tests)} 项）")
