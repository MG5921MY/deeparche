#!/usr/bin/env python3
"""自动压缩 actual attempt → sys_internal start/end（PLAN-000454 T5 / OUT-000738）。

锁定语义（CONTRACT.md「自动压缩 actual attempt 生命周期」/ DEC-000142 D1/D4）：

- start 只在实际摘要尝试开始时落 `sys_internal`（kind=compaction、phase=start、
  source=auto、status=running、operation_id 与 end 严格配对）；check 脉冲不落
  任何 sys_internal；
- end 只在 Loop 完成 apply_compaction（sys_compaction durable + evict +
  projection）后到达；成功引用 summary_event_id（不复制摘要正文），
  apply/persist/projection 失败按真实 stage 进 failed，不得显示 success；
- 事件立即 durable（critical=True）、用户可见/模型不可见（不进 build_messages），
  不得出现 system_notice；
- 未触发/结构性跳过零 start；取消按真实事务结果收口；
- 重复 start/end 按 operation_id 去重；append/展示失败隔离（不改变压缩本体）；
- runtime 夹具证明 `_bind_compaction_notice` 把 observer 接到当前 loop。

运行：python tests/test_compaction_internal_notice.py
"""

from __future__ import annotations

import sys
import warnings
from pathlib import Path
from types import SimpleNamespace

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
from deeparche.core.types import (  # noqa: E402
    CANCELLED_MARKER,
    Part,
    StreamEvent,
    Turn,
)
from deeparche.orch.service.events import TYPE_COMPACTION  # noqa: E402
from deeparche.product.orch.compaction_notice import (  # noqa: E402
    CompactionInternalObserver,
)

_SUMMARY = (
    "## Goal\n- [GOAL] T5 sys_internal\n"
    "## Constraints & Preferences\n- [约束] 不改压缩算法\n"
    "## Completed Work\n- [已执行] start/end 通知\n"
    "## Current State\n- [下一步] 验证\n"
    "## Blockers\n- (none)\n"
    "## Key Decisions\n- [决策] sys_internal\n"
    "## Pending User Asks\n- (none)\n"
    "## Critical Context & Files\n- product/orch/compaction_notice.py\n"
)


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


class _TextLLM:
    def stream(self, messages, tools=None, capabilities=None):
        yield StreamEvent(type="text", delta="ok")
        yield StreamEvent(type="done", content="ok")


class _RecordingJournal:
    """最小 EventJournal：记录 (kind, critical) 与完整事件 dict。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, bool | None]] = []
        self.events: list[dict] = []
        self.flushed = 0

    def sync_existing(self, events):
        self.events.extend(events)

    def append(self, event, *, critical=None):
        self.calls.append((str(event.kind), critical))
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


def _observer(ctx: ContextManager, display: list,
              **kwargs) -> CompactionInternalObserver:
    return CompactionInternalObserver(
        context_getter=lambda: ctx,
        display_getter=lambda: display.append, **kwargs)


def _loop(ctx: ContextManager, policy: CompactionPolicy,
          observer: CompactionInternalObserver, *,
          max_turns: int = 1) -> AgentLoop:
    loop = AgentLoop(llm=_TextLLM(), context=ctx, tools=ToolRegistry(),
                     compaction=policy, max_turns=max_turns)
    loop.set_compaction_observer(observer)
    return loop


def _internals(ctx: ContextManager) -> list[tuple[dict, int]]:
    return [(e.payload, int(e.seq)) for e in ctx.events
            if e.kind == "sys_internal"]


def _sys_compactions(ctx: ContextManager) -> list:
    return [e for e in ctx.events if e.kind == "sys_compaction"]


def _journal_rows(journal: _RecordingJournal,
                  kind: str) -> list[tuple[dict, int]]:
    """durable journal 中的 (payload, seq)——start 可能已移出热窗口。"""
    return [(dict(e.get("payload") or {}), int(e.get("seq") or 0))
            for e in journal.events if e.get("kind") == kind]


def _journal_sys_compactions(journal: _RecordingJournal) -> list[dict]:
    return [e for e in journal.events if e.get("kind") == "sys_compaction"]


def test_success_one_pair_and_model_invisible():
    """成功：恰好一对 start/end；end 在 durable 之后；模型字节零感知。"""
    ctx = _make_ctx()
    journal = _RecordingJournal()
    ctx.attach_event_journal(journal)
    display: list = []
    policy = _policy(_FixedSummarizer())
    loop = _loop(ctx, policy, _observer(ctx, display))
    pulses = list(loop.run_stream("go"))

    rows = _journal_rows(journal, "sys_internal")
    assert len(rows) == 2, rows
    start, start_seq = rows[0]
    end, end_seq = rows[1]
    assert start["phase"] == "start" and end["phase"] == "end", rows
    assert start["kind"] == end["kind"] == "compaction", rows
    assert start["source"] == end["source"] == "auto", rows
    assert start["status"] == "running", start
    assert end["status"] == "succeeded", end
    assert start["operation_id"] and start["operation_id"] == end["operation_id"]
    assert start["started_at"].endswith("Z"), start
    assert end["started_at"] == start["started_at"], (start, end)
    assert end["finished_at"].endswith("Z"), end
    assert start["index"] == end["index"] == 1, rows
    assert start["max_tokens"] == 1000 and start["api_input"] == 850, start
    assert end["context_changed"] is True, end
    assert end["tail_count"] == 3, end
    assert end["duration_ms"] >= 0 and end["finished_at"], end
    assert "stage" not in end and "error_code" not in end, end

    comp = _journal_sys_compactions(journal)
    assert len(comp) == 1, comp
    comp_seq = int(comp[0]["seq"])
    assert start_seq < comp_seq < end_seq, (start_seq, comp_seq, end_seq)
    assert end["summary_event_id"] == comp[0]["event_id"], (end, comp[0])
    assert "summary" not in end, "不得复制摘要正文"

    # critical=True（durable 策略显式覆盖）
    internal_calls = [c for c in journal.calls if c[0] == "sys_internal"]
    assert len(internal_calls) == 2, journal.calls
    assert all(c[1] is True for c in internal_calls), journal.calls

    # 用户可见/模型不可见：不进 turns、不进 build_messages、无 system_notice
    assert not any(getattr(t, "role", "") == "internal" for t in ctx.turns)
    messages = ctx.build_messages(mark_sent=False)
    assert "自动压缩" not in str(messages), messages
    assert not [e for e in ctx.events
                if e.kind in ("sys_notice", "notice")], ctx.events

    # check 脉冲仍在流里（展示语义分离）；即时展示 = 一对 actual DisplayEvent
    assert [e.delta for e in pulses if e.type == "compaction"] == [
        "start", "end"], [e.delta for e in pulses if e.type == "compaction"]
    assert [ev.type for ev in display] == [TYPE_COMPACTION, TYPE_COMPACTION]
    assert [ev.extra.get("phase") for ev in display] == ["start", "end"]
    assert [ev.extra.get("operation_id") for ev in display] == [
        start["operation_id"], start["operation_id"]]
    assert display[0].extra.get("text").startswith("自动压缩开始")
    assert "自动压缩完成" in display[1].extra.get("text")
    print("✅ 成功：恰好一对 sys_internal；end 在 durable 后；模型不可见/即时展示")


def test_summary_failure_end_real_context():
    """summary 失败：start + failed/summary；context_changed=false，不显示成功。"""
    ctx = _make_ctx()
    journal = _RecordingJournal()
    ctx.attach_event_journal(journal)
    display: list = []
    policy = _policy(_NoneSummarizer())
    loop = _loop(ctx, policy, _observer(ctx, display))
    list(loop.run_stream("go"))

    rows = _journal_rows(journal, "sys_internal")
    assert len(rows) == 2, rows
    end = rows[1][0]
    assert end["status"] == "failed", end
    assert end["stage"] == COMPACTION_STAGE_SUMMARY, end
    assert end["error_code"] == "summary_error", end
    assert end["context_changed"] is False, end
    assert "摘要生成失败" in end["text"], end
    assert "上下文未改动" in end["text"], end
    assert "完成" not in end["text"], end
    assert "自动压缩完成" not in display[-1].extra.get("text"), display
    assert not _sys_compactions(ctx), "summary 失败不得写 sys_compaction"
    print("✅ summary 失败：failed/summary；context_changed=false；不显示成功")


def test_summary_timeout_end():
    """summary 超时：failed/summary/summary_timeout（真实错误码）。"""
    ctx = _make_ctx()
    journal = _RecordingJournal()
    ctx.attach_event_journal(journal)
    display: list = []
    policy = _policy(_TimeoutSummarizer())
    loop = _loop(ctx, policy, _observer(ctx, display))
    list(loop.run_stream("go"))
    end = _journal_rows(journal, "sys_internal")[1][0]
    assert end["status"] == "failed" and end["stage"] == COMPACTION_STAGE_SUMMARY
    assert end["error_code"] == "summary_timeout", end
    assert "摘要超时" in end["text"], end
    print("✅ summary 超时：failed/summary/summary_timeout")


def test_apply_failure_not_success():
    """apply 失败：failed/apply、context_changed=false；异常原样抛出。"""
    ctx = _make_ctx()
    journal = _RecordingJournal()
    ctx.attach_event_journal(journal)
    display: list = []
    policy = _policy(_FixedSummarizer())

    def _fail_apply(info):
        raise ContextWindowError("apply boom")

    ctx.apply_compaction = _fail_apply
    loop = _loop(ctx, policy, _observer(ctx, display))
    try:
        list(loop.run_stream("go"))
    except ContextWindowError as exc:
        assert "apply boom" in str(exc), exc
    else:
        raise AssertionError("apply 失败必须原样抛出（fail-closed）")

    rows = _journal_rows(journal, "sys_internal")
    assert len(rows) == 2, rows
    end = rows[1][0]
    assert end["status"] == "failed" and end["stage"] == COMPACTION_STAGE_APPLY
    assert end["error_code"] == "apply_error", end
    assert end["context_changed"] is False, end
    assert "应用压缩结果失败" in end["text"], end
    assert "自动压缩完成" not in display[-1].extra.get("text"), display
    print("✅ apply 失败：failed/apply；context_changed=false；原异常上抛")


def test_persist_failure_not_success():
    """durable 写失败：failed/persist；不显示成功；无半套 sys_compaction。"""
    ctx = _make_ctx()
    journal = _FailCompactionJournal()
    ctx.attach_event_journal(journal)
    display: list = []
    policy = _policy(_FixedSummarizer())
    loop = _loop(ctx, policy, _observer(ctx, display))
    try:
        list(loop.run_stream("go"))
    except OSError as exc:
        assert "disk full" in str(exc), exc
    else:
        raise AssertionError("persist 失败必须原样抛出")

    end = _journal_rows(journal, "sys_internal")[1][0]
    assert end["status"] == "failed" and end["stage"] == COMPACTION_STAGE_PERSIST
    assert end["error_code"] == "persist_error", end
    assert end["context_changed"] is False, end
    assert "写入压缩结果失败" in end["text"], end
    assert "自动压缩完成" not in display[-1].extra.get("text"), display
    assert not _sys_compactions(ctx), "persist 失败不得有半套 durable"
    print("✅ persist 失败：failed/persist；context_changed=false；失败可见")


def test_projection_failure_not_success():
    """durable 后投影失败：failed/projection，context_changed=true，仍不显示成功。"""
    ctx = _make_ctx()
    journal = _RecordingJournal()
    ctx.attach_event_journal(journal)
    display: list = []
    policy = _policy(_FixedSummarizer())
    orig_project = ctx._project_turns

    def _fail_projection():
        if _sys_compactions(ctx):
            raise RuntimeError("projection boom")
        return orig_project()

    ctx._project_turns = _fail_projection
    loop = _loop(ctx, policy, _observer(ctx, display))
    try:
        list(loop.run_stream("go"))
    except RuntimeError as exc:
        assert "projection boom" in str(exc), exc
    else:
        raise AssertionError("projection 失败必须原样抛出")

    end = _journal_rows(journal, "sys_internal")[1][0]
    assert end["status"] == "failed", end
    assert end["stage"] == COMPACTION_STAGE_PROJECTION, end
    assert end["error_code"] == "projection_error", end
    assert end["context_changed"] is True, "durable 已写 ⇒ context_changed=true"
    comp = _journal_sys_compactions(journal)
    assert comp and end["summary_event_id"] == comp[0]["event_id"], (end, comp)
    assert "上下文投影刷新失败" in end["text"], end
    assert "压缩结果已写入" in end["text"], end
    assert "自动压缩完成" not in display[-1].extra.get("text"), display
    print("✅ projection 失败：failed/projection；context_changed=true；不显示成功")


def test_cancelled_end_and_no_success():
    """消费方在 check 脉冲间关闭（apply 之前）：end=cancelled，不悬挂。"""
    ctx = _make_ctx()
    journal = _RecordingJournal()
    ctx.attach_event_journal(journal)
    display: list = []
    policy = _policy(_FixedSummarizer())
    loop = _loop(ctx, policy, _observer(ctx, display))
    gen = loop.run_stream("go")
    pulses = 0
    for ev in gen:
        if ev.type != "compaction":
            continue
        pulses += 1
        if pulses == 2:
            gen.close()
            break

    rows = _journal_rows(journal, "sys_internal")
    assert len(rows) == 2, rows
    end = rows[1][0]
    assert end["status"] == "cancelled", end
    assert end["context_changed"] is False, end
    assert "已取消" in end["text"], end
    assert "自动压缩完成" not in display[-1].extra.get("text"), display
    assert policy.pending_attempt is None, policy.pending_attempt
    assert not _sys_compactions(ctx)
    print("✅ 取消：end=cancelled；context_changed=false；无悬挂 start")


def test_no_trigger_no_start():
    """未越 hard（仅 check 脉冲）：零 sys_internal、零 actual 展示。"""
    ctx = _make_ctx()
    journal = _RecordingJournal()
    ctx.attach_event_journal(journal)
    display: list = []
    policy = _policy(_FixedSummarizer())
    policy.api_input = 700                     # < hard(800)
    loop = _loop(ctx, policy, _observer(ctx, display))
    list(loop.run_stream("go"))

    assert not _journal_rows(journal, "sys_internal"), journal.events
    assert not _internals(ctx), _internals(ctx)
    assert not display, display
    assert policy.pending_attempt is None
    print("✅ 未触发/结构性跳过：零 start/end；check 不落 sys_internal")


def test_duplicate_start_end_deduped():
    """重复 start/end（同 operation_id）只落/展示一次。"""
    ctx = ContextManager("SYS")
    display: list = []
    observer = _observer(ctx, display)
    attempt = SimpleNamespace(
        operation_id="cmp-dupe", started_at="2026-12-16T00:00:00Z",
        index=1, max_tokens=1000, api_input=900)
    result = SimpleNamespace(
        status="succeeded", stage="", error_code="", context_changed=True,
        summary_event_id="evt-1", tail_count=2, duration_ms=5,
        finished_at="2026-12-16T00:00:01Z")

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        observer.on_compaction_start(attempt)
        observer.on_compaction_start(attempt)
        observer.on_compaction_end(attempt, result)
        observer.on_compaction_end(attempt, result)

    rows = _internals(ctx)
    assert [p["phase"] for p, _ in rows] == ["start", "end"], rows
    assert len(display) == 2, display
    assert any("重复 start" in str(w.message) for w in caught), caught
    assert any("重复 end" in str(w.message) for w in caught), caught
    print("✅ 重复 start/end：按 operation_id 去重（durable/展示各一次）")


def test_append_failure_isolated():
    """sys_internal 写失败：压缩本体仍成功；无展示；告警可见。"""
    ctx = _make_ctx()
    display: list = []
    policy = _policy(_FixedSummarizer())
    orig_append = ctx.append_control

    def _fail_internal(kind, payload, *, critical=None):
        if kind == "sys_internal":
            raise OSError("internal write boom")
        return orig_append(kind, payload, critical=critical)

    ctx.append_control = _fail_internal
    loop = _loop(ctx, policy, _observer(ctx, display))
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        events = list(loop.run_stream("go"))
    assert events[-1].type == "done", events[-1]
    assert len(_sys_compactions(ctx)) == 1, "压缩本体不受通知写入失败影响"
    assert not _internals(ctx), _internals(ctx)
    assert not display, display
    assert any("sys_internal start 写入失败" in str(w.message)
               for w in caught), [str(w.message) for w in caught]
    assert any("sys_internal end 写入失败" in str(w.message)
               for w in caught), [str(w.message) for w in caught]
    print("✅ sys_internal 写失败隔离：压缩成功；无展示；告警可见")


def test_runtime_facade_binds_current_loop():
    """`_bind_compaction_notice` 把 observer 接到当前 loop（runtime 接线点）。"""
    from deeparche.product.api.runtime import SessionRuntime as _Facade

    ctx = _make_ctx()
    journal = _RecordingJournal()
    ctx.attach_event_journal(journal)
    display: list = []
    policy = _policy(_FixedSummarizer())
    loop = AgentLoop(llm=_TextLLM(), context=ctx, tools=ToolRegistry(),
                     compaction=policy, max_turns=1)
    manager = SimpleNamespace(
        components=SimpleNamespace(context=ctx, loop=loop),
        _compaction_notice=None,
        _turn_event_sink=display.append,
    )
    facade = object.__new__(_Facade)
    object.__setattr__(facade, "_manager", manager)
    facade._bind_compaction_notice()

    assert isinstance(manager._compaction_notice, CompactionInternalObserver)
    assert loop.compaction.attempt_observer is manager._compaction_notice
    list(loop.run_stream("go"))
    rows = _journal_rows(journal, "sys_internal")
    assert [p["phase"] for p, _ in rows] == ["start", "end"], rows
    assert len(display) == 2, display
    print("✅ runtime 接线：当前 loop 被接到 observer；start/end 落盘并即时展示")


if __name__ == "__main__":
    setup_stdout()
    tests = [
        test_success_one_pair_and_model_invisible,
        test_summary_failure_end_real_context,
        test_summary_timeout_end,
        test_apply_failure_not_success,
        test_persist_failure_not_success,
        test_projection_failure_not_success,
        test_cancelled_end_and_no_success,
        test_no_trigger_no_start,
        test_duplicate_start_end_deduped,
        test_append_failure_isolated,
        test_runtime_facade_binds_current_loop,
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
        print(f"compaction internal notice 测试: {len(tests) - failed}/"
              f"{len(tests)} 通过，{failed} 失败 ❌")
        sys.exit(1)
    print(f"compaction internal notice 测试全部通过 ✅（{len(tests)} 项）")
