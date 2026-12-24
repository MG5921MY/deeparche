#!/usr/bin/env python3
"""实际压缩尝试 observer 与 Loop finalize（PLAN-000454 T2 / OUT-000737）。

锁定语义（CONTRACT.md「自动压缩 actual attempt 生命周期」/ DEC-000142 D1）：

- actual attempt 的 start 只在 policy **真正进入摘要**时发出；未触发/soft/
  结构性跳过（no_turns/nothing_older/nothing_foldable/below_economy/防抖）
  没有任何 start/end；
- Loop 在 maybe_compact + context.apply_compaction（sys_compaction durable +
  evict + projection）**全部结束**后才 finalize end；apply/persist/projection
  失败按真实 stage 进入 failed end（context_changed 只在 durable 已写时为真），
  不得提前 success；异常/中断原样抛出（fail-closed 不变）；
- observer 异常被隔离，不改变压缩本体结果；check 脉冲不冒充 actual attempt；
- start/end 由 operation_id 严格配对，operation_id 每次尝试唯一。

运行：python tests/test_compaction_attempt_observer.py
"""

from __future__ import annotations

import sys
import warnings
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401

from deeparche.core.compaction import (  # noqa: E402
    COMPACTION_STAGE_APPLY,
    COMPACTION_STAGE_PERSIST,
    COMPACTION_STAGE_PROJECTION,
    COMPACTION_STAGE_SUMMARY,
    SCHEMA_STATUS_EXACT,
    CompactionPolicy,
    NoResponseTimeout,
    Summarizer,
    SummaryResult,
)
from deeparche.core.context import ContextManager  # noqa: E402
from deeparche.core.event_window import ContextWindowError  # noqa: E402
from deeparche.core.loop import AgentLoop  # noqa: E402
from deeparche.core.tools import ToolRegistry  # noqa: E402
from deeparche.core.turn_token import TurnToken  # noqa: E402
from deeparche.core.types import (  # noqa: E402
    CANCELLED_MARKER,
    Part,
    StreamEvent,
    Turn,
)

_SUMMARY = (
    "## Goal\n- [GOAL] T2 observer\n"
    "## Constraints & Preferences\n- [约束] 不改压缩算法\n"
    "## Completed Work\n- [已执行] start/end 事实\n"
    "## Current State\n- [下一步] 验证\n"
    "## Blockers\n- (none)\n"
    "## Key Decisions\n- [决策] Loop finalize\n"
    "## Pending User Asks\n- (none)\n"
    "## Critical Context & Files\n- core/compaction.py\n"
)


def _turn(role: str, text: str) -> Turn:
    return Turn(role=role, parts=[Part(type="text", text=text)])


def _make_ctx(rounds: int = 6) -> ContextManager:
    ctx = ContextManager("SYS")
    for i in range(rounds):
        ctx.add_user(f"用户问题 {i}（历史内容）" * 2)
        ctx.add_assistant(Turn(role="assistant", parts=[
            Part(type="text", text=f"助手回答 {i}" + "内容" * 40)]))
    return ctx


class _FixedSummarizer(Summarizer):
    def summarize(self, messages, instructions="", **kwargs):
        return SummaryResult(_SUMMARY, SCHEMA_STATUS_EXACT)


class _NoneSummarizer(Summarizer):
    def summarize(self, messages, instructions="", **kwargs):
        return None


class _TimeoutSummarizer(Summarizer):
    def summarize(self, messages, instructions="", **kwargs):
        raise NoResponseTimeout("summarizer hang")


class _FlakySummarizer(Summarizer):
    """第一次失败、第二次成功（operation 身份唯一性用）。"""

    def __init__(self) -> None:
        self.calls = 0

    def summarize(self, messages, instructions="", **kwargs):
        self.calls += 1
        if self.calls == 1:
            return None
        return SummaryResult(_SUMMARY, SCHEMA_STATUS_EXACT)


class _CancelOnSummarize(Summarizer):
    """摘要期间取消回合（压缩本体不得被 observer/取消语义破坏）。"""

    def __init__(self) -> None:
        self.loop: AgentLoop | None = None

    def summarize(self, messages, instructions="", **kwargs):
        if self.loop is not None:
            self.loop.cancel("test-cancel")
        return SummaryResult(_SUMMARY, SCHEMA_STATUS_EXACT)


class _TextLLM:
    """纯文本 LLM：回合一次 LLM 调用收敛，无工具。"""

    def stream(self, messages, tools=None, capabilities=None):
        yield StreamEvent(type="text", delta="ok")
        yield StreamEvent(type="done", content="ok")


class _Sink:
    """记录 start/end；可在 end 回调内检查 durable/投影顺序。"""

    def __init__(self, *, ctx: ContextManager | None = None,
                 journal: "_RecordingJournal | None" = None,
                 fail_start: bool = False,
                 fail_end: bool = False) -> None:
        self.ctx = ctx
        self.journal = journal
        self.fail_start = fail_start
        self.fail_end = fail_end
        self.starts: list = []
        self.ends: list = []
        self.event_kinds_at_end: list[str] | None = None
        self.journal_kinds_at_end: list[str] | None = None

    def on_compaction_start(self, attempt) -> None:
        if self.fail_start:
            raise RuntimeError("observer start boom")
        self.starts.append(attempt)

    def on_compaction_end(self, attempt, result) -> None:
        if self.ctx is not None:
            self.event_kinds_at_end = [e.kind for e in self.ctx.events]
        if self.journal is not None:
            self.journal_kinds_at_end = [
                str(e.get("kind") or "") for e in self.journal.events]
        self.ends.append((attempt, result))
        if self.fail_end:
            raise RuntimeError("observer end boom")


class _RecordingJournal:
    """最小 EventJournal：记录 append 的 dict（同步既有事件）。"""

    def __init__(self) -> None:
        self.events: list[dict] = []
        self.flushed = 0

    def sync_existing(self, events):
        self.events.extend(events)

    def append(self, event, *, critical=None):
        self.events.append(event.to_dict())

    def flush(self):
        self.flushed += 1


class _FailCompactionJournal(_RecordingJournal):
    """只让 sys_compaction 的 durable 写失败（persist 阶段）。"""

    def append(self, event, *, critical=None):
        if event.kind == "sys_compaction":
            raise OSError("disk full")
        super().append(event, critical=critical)


def _policy(summarizer: Summarizer, **overrides) -> CompactionPolicy:
    kwargs = dict(max_tokens=1000, tail_turns=2, tail_tokens=0,
                  pinned_user_policy="none", summarizer=summarizer)
    kwargs.update(overrides)
    policy = CompactionPolicy(**kwargs)
    policy.api_input = 850           # hard=800 / force=900 ⇒ 越 hard 未 force
    return policy


def _loop(ctx: ContextManager, policy: CompactionPolicy,
          sink: _Sink, *, max_turns: int = 1) -> AgentLoop:
    loop = AgentLoop(llm=_TextLLM(), context=ctx, tools=ToolRegistry(),
                     compaction=policy, max_turns=max_turns)
    loop.set_compaction_observer(sink)
    return loop


def _sys_compaction_events(ctx: ContextManager) -> list:
    return [e for e in ctx.events if e.kind == "sys_compaction"]


def test_success_start_end_only_after_durable():
    """成功：恰好一对 start/end；end 在 durable sys_compaction 之后。"""
    ctx = _make_ctx()
    journal = _RecordingJournal()
    ctx.attach_event_journal(journal)
    sink = _Sink(ctx=ctx, journal=journal)
    policy = _policy(_FixedSummarizer())
    loop = _loop(ctx, policy, sink)
    events = list(loop.run_stream("go"))

    assert len(sink.starts) == 1, sink.starts
    assert len(sink.ends) == 1, sink.ends
    attempt, result = sink.ends[0]
    assert attempt is sink.starts[0], "start/end 必须配对同一 attempt"
    assert attempt.status == "running", attempt
    assert attempt.operation_id.startswith("cmp-"), attempt
    assert attempt.index == 1 and attempt.max_tokens == 1000, attempt
    assert attempt.api_input == 850, attempt
    assert attempt.started_at.endswith("Z"), attempt.started_at
    assert result.status == "succeeded", result
    assert result.stage == "" and result.error_code == "", result
    assert result.context_changed is True, result
    assert result.tail_count == 3, result  # u5 + a5 + 当前 user "go"
    assert result.duration_ms >= 0, result
    assert result.finished_at.endswith("Z"), result.finished_at
    # end 时 durable 已写（journal 中 sys_compaction 已存在）
    assert sink.journal_kinds_at_end is not None
    assert "sys_compaction" in sink.journal_kinds_at_end, \
        sink.journal_kinds_at_end
    assert "sys_compaction" in (sink.event_kinds_at_end or []), \
        sink.event_kinds_at_end
    # summary_event_id 只引用 durable sys_compaction
    comp = _sys_compaction_events(ctx)[0]
    assert result.summary_event_id == comp.event_id, (result, comp)
    assert comp.payload.get("index") == attempt.index, comp.payload
    # check 脉冲仍存在（display 语义分离），但不等于 actual attempt
    pulses = [e for e in events if e.type == "compaction"]
    assert [p.delta for p in pulses] == ["start", "end"], pulses
    assert events[-1].type == "done", events[-1]
    print("✅ 成功：start/end 配对，end 在 durable/evict/projection 之后")


def test_summary_failure_end_stage_summary():
    """summary 返回 None：start+failed end（stage=summary），上下文不变。"""
    ctx = _make_ctx()
    sink = _Sink(ctx=ctx)
    policy = _policy(_NoneSummarizer())
    loop = _loop(ctx, policy, sink)
    before = [(t.role, t.kind, t.text) for t in ctx.turns]
    list(loop.run_stream("go"))

    assert len(sink.starts) == 1 and len(sink.ends) == 1
    attempt, result = sink.ends[0]
    assert attempt is sink.starts[0]
    assert result.status == "failed" and result.stage == COMPACTION_STAGE_SUMMARY
    assert result.error_code == "summary_error", result
    assert result.context_changed is False and result.summary_event_id is None
    assert not _sys_compaction_events(ctx), "summary 失败不得写 sys_compaction"
    assert policy.stuck_reason == "summary_failed"
    assert policy.last_compaction == {}
    # 上下文不变（只多了本回合 user/assistant，不出现压缩标记）
    assert not any(t.kind == "compaction" for t in ctx.turns)
    assert len(ctx.turns) == len(before) + 2, (before, ctx.turns)
    print("✅ summary 失败：failed/summary，context_changed=false，无压缩写入")


def test_summary_timeout_error_code():
    """摘要器抛 NoResponseTimeout：error_code=summary_timeout。"""
    ctx = _make_ctx()
    sink = _Sink(ctx=ctx)
    policy = _policy(_TimeoutSummarizer())
    loop = _loop(ctx, policy, sink)
    list(loop.run_stream("go"))
    assert len(sink.ends) == 1, sink.ends
    result = sink.ends[0][1]
    assert result.status == "failed" and result.stage == COMPACTION_STAGE_SUMMARY
    assert result.error_code == "summary_timeout", result
    assert result.context_changed is False
    print("✅ summary timeout：failed/summary/summary_timeout")


def test_structural_skips_have_no_start():
    """未触发/soft/结构性跳过：没有 start/end，也没有 pending attempt。"""
    sink = _Sink()

    p_soft = _policy(_FixedSummarizer())
    p_soft.attempt_observer = sink
    p_soft.api_input = 700                     # < hard(800)
    assert p_soft.maybe_compact(_make_ctx().turns) is None

    p_no_turns = _policy(_FixedSummarizer())
    p_no_turns.attempt_observer = sink
    assert p_no_turns.maybe_compact([_turn("user", "only")]) is None

    p_older = _policy(_FixedSummarizer(), tail_turns=3)
    p_older.attempt_observer = sink
    assert p_older.maybe_compact(
        _make_ctx(rounds=2).turns) is None

    p_foldable = _policy(_FixedSummarizer(), tail_turns=1,
                         pinned_user_policy="all")
    p_foldable.attempt_observer = sink
    assert p_foldable.maybe_compact([
        _turn("user", f"用户 {i}") for i in range(4)]) is None

    p_economy = _policy(_FixedSummarizer(), economy_min_tokens=10**9)
    p_economy.attempt_observer = sink
    assert p_economy.maybe_compact(_make_ctx().turns) is None

    p_stuck = _policy(_FixedSummarizer())
    p_stuck.attempt_observer = sink
    p_stuck._stuck = True
    assert p_stuck.maybe_compact(_make_ctx().turns) is None

    assert not sink.starts, sink.starts
    assert not sink.ends, sink.ends
    for policy in (p_soft, p_no_turns, p_older, p_foldable,
                   p_economy, p_stuck):
        assert policy.pending_attempt is None, policy.pending_attempt
    print("✅ 未触发/soft/结构性跳过：零 start/end、无 pending attempt")


def test_check_pulse_is_not_actual_attempt():
    """check 脉冲存在 ≠ actual attempt；不产生 start/end 或 sys_internal。"""
    ctx = _make_ctx()
    sink = _Sink(ctx=ctx)
    policy = _policy(_FixedSummarizer())
    policy.api_input = 700                     # 未越 hard，仅 check 脉冲
    loop = _loop(ctx, policy, sink)
    events = list(loop.run_stream("go"))
    pulses = [e for e in events if e.type == "compaction"]
    assert [p.delta for p in pulses] == ["start", "end"], pulses
    assert not sink.starts and not sink.ends
    assert not [e for e in ctx.events if e.kind == "sys_internal"]
    print("✅ check 脉冲 ≠ actual attempt（无 observer 调用/无 sys_internal）")


def test_apply_failure_end_stage_apply():
    """apply 校验失败：failed/apply，context_changed=false，原异常照抛。"""
    ctx = _make_ctx()
    sink = _Sink(ctx=ctx)
    policy = _policy(_FixedSummarizer())

    def _fail_apply(info):
        raise ContextWindowError("apply boom")

    ctx.apply_compaction = _fail_apply
    loop = _loop(ctx, policy, sink)
    try:
        list(loop.run_stream("go"))
    except ContextWindowError as exc:
        assert "apply boom" in str(exc), exc
    else:
        raise AssertionError("apply 失败必须原样抛出（fail-closed）")

    assert len(sink.starts) == 1 and len(sink.ends) == 1
    result = sink.ends[0][1]
    assert result.status == "failed" and result.stage == COMPACTION_STAGE_APPLY
    assert result.error_code == "apply_error", result
    assert result.context_changed is False
    assert result.summary_event_id is None
    print("✅ apply 失败：failed/apply，不报 success，异常原样抛出")


def test_persist_failure_end_stage_persist():
    """durable 写失败：failed/persist，context_changed=false，事件未落。"""
    ctx = _make_ctx()
    journal = _FailCompactionJournal()
    ctx.attach_event_journal(journal)
    sink = _Sink(ctx=ctx)
    policy = _policy(_FixedSummarizer())
    loop = _loop(ctx, policy, sink)
    try:
        list(loop.run_stream("go"))
    except OSError as exc:
        assert "disk full" in str(exc), exc
    else:
        raise AssertionError("persist 失败必须原样抛出")

    assert len(sink.ends) == 1, sink.ends
    result = sink.ends[0][1]
    assert result.status == "failed" and result.stage == COMPACTION_STAGE_PERSIST
    assert result.error_code == "persist_error", result
    assert result.context_changed is False
    assert not _sys_compaction_events(ctx), "persist 失败不得有半套 durable"
    print("✅ persist 失败：failed/persist，context_changed=false")


def test_projection_failure_end_stage_projection():
    """durable 后 evict/投影失败：failed/projection，context_changed=true。"""
    ctx = _make_ctx()
    journal = _RecordingJournal()
    ctx.attach_event_journal(journal)
    sink = _Sink(ctx=ctx, journal=journal)
    policy = _policy(_FixedSummarizer())
    orig_project = ctx._project_turns

    def _fail_projection():
        if _sys_compaction_events(ctx):
            raise RuntimeError("projection boom")
        return orig_project()

    ctx._project_turns = _fail_projection
    loop = _loop(ctx, policy, sink)
    try:
        list(loop.run_stream("go"))
    except RuntimeError as exc:
        assert "projection boom" in str(exc), exc
    else:
        raise AssertionError("projection 失败必须原样抛出")

    assert len(sink.ends) == 1, sink.ends
    result = sink.ends[0][1]
    assert result.status == "failed"
    assert result.stage == COMPACTION_STAGE_PROJECTION, result
    assert result.error_code == "projection_error", result
    assert result.context_changed is True, "durable 已写 ⇒ context_changed=true"
    comp = _sys_compaction_events(ctx)
    assert comp and result.summary_event_id == comp[0].event_id, (result, comp)
    print("✅ projection 失败：failed/projection，context_changed=true")


def test_observer_exceptions_isolated():
    """observer start/end 异常：不改变压缩本体（仍成功、仍写 durable）。"""
    ctx = _make_ctx()
    sink = _Sink(ctx=ctx, fail_start=True, fail_end=True)
    policy = _policy(_FixedSummarizer())
    loop = _loop(ctx, policy, sink)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        events = list(loop.run_stream("go"))
    assert events[-1].type == "done", events[-1]
    comps = _sys_compaction_events(ctx)
    assert len(comps) == 1, "observer 异常不得回滚已完成的压缩"
    assert policy.pending_attempt is None, "end 必须被交付并清理未决 attempt"
    assert len(sink.ends) == 1, "end 回调已尝试（记录后才失败）"
    assert not sink.starts, "start 回调在记录前失败"
    assert any("attempt observer" in str(w.message) for w in caught), \
        [str(w.message) for w in caught]
    print("✅ observer 异常隔离：压缩仍成功、end 未吞、无悬挂 attempt")


def test_cancelled_before_compaction_has_no_attempt():
    """回合在压缩检查前已取消：不进入压缩，不得产生 start/end。"""
    ctx = _make_ctx()
    sink = _Sink(ctx=ctx)
    policy = _policy(_FixedSummarizer())
    loop = _loop(ctx, policy, sink)
    parent = TurnToken()
    parent.cancel("user")
    loop.bind_parent_turn_token(parent)
    events = list(loop.run_stream("go"))
    assert events[-1].type == "done", events[-1]
    assert events[-1].content == CANCELLED_MARKER, events[-1]
    assert not sink.starts and not sink.ends
    assert policy.pending_attempt is None
    print("✅ 压缩前取消：零 start/end（不伪造 attempt）")


def test_cancel_during_summary_keeps_real_result():
    """摘要期间取消：压缩本体按真实结果收口；end 不悬挂/不伪失败。"""
    ctx = _make_ctx()
    sink = _Sink(ctx=ctx)
    summ = _CancelOnSummarize()
    policy = _policy(summ)
    loop = _loop(ctx, policy, sink)
    summ.loop = loop
    events = list(loop.run_stream("go"))
    assert any(e.type == "done" and e.content == CANCELLED_MARKER
               for e in events), [e.type for e in events]
    assert len(sink.starts) == 1 and len(sink.ends) == 1
    result = sink.ends[0][1]
    assert result.status == "succeeded", result
    assert result.context_changed is True
    assert len(_sys_compaction_events(ctx)) == 1
    print("✅ 摘要中取消：end 按真实事务结果（succeeded），不悬挂")


def test_consumer_close_between_pulses_finalizes_cancelled():
    """消费方在 check 脉冲间关闭流（apply 之前）：end=cancelled，不悬挂。"""
    ctx = _make_ctx()
    sink = _Sink(ctx=ctx)
    policy = _policy(_FixedSummarizer())
    loop = _loop(ctx, policy, sink)
    gen = loop.run_stream("go")
    pulses = 0
    for ev in gen:
        if ev.type != "compaction":
            continue
        pulses += 1
        if pulses == 2:                 # check 脉冲 end（actual apply 尚未发生）
            gen.close()
            break
    assert len(sink.starts) == 1, sink.starts
    assert len(sink.ends) == 1, sink.ends
    result = sink.ends[0][1]
    assert result.status == "cancelled", result
    assert result.context_changed is False, "apply 未发生 ⇒ 上下文未改变"
    assert policy.pending_attempt is None
    assert not _sys_compaction_events(ctx)
    print("✅ 消费方中断（GeneratorExit）：end=cancelled，无悬挂 start")


def test_operation_ids_unique_across_attempts():
    """每次尝试 operation_id 唯一；两次尝试恰好各一对 start/end。"""
    ctx = _make_ctx()
    sink = _Sink(ctx=ctx)
    summ = _FlakySummarizer()
    policy = _policy(summ)
    loop = _loop(ctx, policy, sink)

    list(loop.run_stream("go-1"))
    assert len(sink.starts) == 1 and len(sink.ends) == 1
    first = sink.ends[0][1]
    assert first.status == "failed" and first.stage == COMPACTION_STAGE_SUMMARY

    list(loop.run_stream("go-2"))
    assert len(sink.starts) == 2 and len(sink.ends) == 2
    second = sink.ends[1][1]
    assert second.status == "succeeded", second
    a1, a2 = sink.starts[0], sink.starts[1]
    assert a1.operation_id != a2.operation_id, (a1, a2)
    assert a1.index == a2.index == 1, "失败尝试不递增压缩序号"
    print("✅ operation_id 每次尝试唯一；失败/成功各一对 start/end")


if __name__ == "__main__":
    setup_stdout()
    tests = [
        test_success_start_end_only_after_durable,
        test_summary_failure_end_stage_summary,
        test_summary_timeout_error_code,
        test_structural_skips_have_no_start,
        test_check_pulse_is_not_actual_attempt,
        test_apply_failure_end_stage_apply,
        test_persist_failure_end_stage_persist,
        test_projection_failure_end_stage_projection,
        test_observer_exceptions_isolated,
        test_cancelled_before_compaction_has_no_attempt,
        test_cancel_during_summary_keeps_real_result,
        test_consumer_close_between_pulses_finalizes_cancelled,
        test_operation_ids_unique_across_attempts,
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
        print(f"compaction attempt observer 测试: {len(tests) - failed}/"
              f"{len(tests)} 通过，{failed} 失败 ❌")
        sys.exit(1)
    print(f"compaction attempt observer 测试全部通过 ✅（{len(tests)} 项）")
