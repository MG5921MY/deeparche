#!/usr/bin/env python3
"""生产压缩/窗口长跑压测（默认 300 轮；L3：`--turns 3000`）。

与旧 fixture 的差别（Phase 5b）：
- 使用**生产** `CompactionPolicy` + `ContextManager.apply_compaction`（真实
  durable 压缩/窗口 + 热事件 evict），不再 `max_tokens=10M` 关闭压缩；
- 摘要器是本地 deterministic `Summarizer`（不发网络、不依赖真实模型）；
- 每 50 轮 resume 使用 `FileSessionStore.load_window` 的窗口 checkpoint +
  tail（`ContextManager.from_window`），不再 `from_events` 全量重载；
- `messages_log` 每轮由当前展示尾页刷新；
- 指标：RSS 峰值/斜率、prefix_breaks、投影耗时、热窗口规模。

输出（终端只打印进度摘要，避免刷屏）：
- JSON 报告：`.tmp/soak_test/soak_test_report.json`（--report 可改）；
- L3 守卫：RSS ≤ 240MB、1000 轮后斜率 ≤ 0.06MB/turn、prefix_breaks=0。

只读：不写会话/配置（事件日志落 scratch 临时目录，结束即清理）。
运行（仓库根）：
    python code/deeparche/tests/conditional/stress_300.py
    python code/deeparche/tests/conditional/stress_300.py --turns 3000
"""

from __future__ import annotations

import argparse
import gc
import json
import statistics
import sys
import tempfile
import time
import tracemalloc
from pathlib import Path

_REPO = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(_REPO / "code"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]
                       / "support" / "cache_p0"))

from deeparche.core.compaction import (  # noqa: E402
    SCHEMA_STATUS_SOFT_FALLBACK,
    CompactionPolicy,
    Summarizer,
    SummaryResult,
)
from deeparche.core.context import ContextManager  # noqa: E402
from deeparche.core.event_window import ContextWindowCheckpoint  # noqa: E402
from deeparche.orch.event_journal import EventJournal  # noqa: E402
from deeparche.orch.session import FileSessionStore  # noqa: E402
from deeparche.tests.support.cache_p0.harness import (  # noqa: E402
    FakeBackground, _response as harness_response,
    make_loop_with_context, run_user,
)
from deeparche.product.orch.turn_boundary import flush_turn_boundary  # noqa: E402
from mock_provider import MockProvider, PrefixAuditor  # noqa: E402

_MILESTONES = (100, 1000, 3000)
_SYSTEM = "MOCK-SYSTEM"
_SESSION_ID = "live-window"
_RESUME_EVERY = 50


def _rss_mb() -> float:
    try:
        import psutil
        return psutil.Process().memory_info().rss / (1024 * 1024)
    except Exception:  # noqa: BLE001
        return -1.0


def _project_ms(ctx: ContextManager, repeats: int = 3) -> float:
    samples = []
    for _ in range(repeats):
        t0 = time.perf_counter()
        ctx.build_request(mark_sent=False)
        samples.append((time.perf_counter() - t0) * 1000.0)
    return round(statistics.median(samples), 3)


def _estimate_input_tokens(messages: list[dict]) -> int:
    """本地 usage 估算（≈ 4 字符/token；只用于驱动生产压缩阈值）。"""
    total = 0
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, str):
            total += len(content)
        elif content:
            total += len(json.dumps(content, ensure_ascii=False))
        for call in msg.get("tool_calls") or []:
            total += len(json.dumps(call.get("function") or {},
                                    ensure_ascii=False))
    return max(1, total // 4 + 8 * len(messages))


class DeterministicSummarizer(Summarizer):
    """本地确定性摘要（不发网络）；同时登记一次压缩缓存纪元。"""

    def __init__(self, auditor: PrefixAuditor) -> None:
        self._auditor = auditor
        self.calls = 0

    def summarize(self, messages: list[dict], instructions: str = "",
                  *, session: dict | None = None,
                  event_context=None) -> SummaryResult | None:
        self.calls += 1
        # 压缩后下一请求必然换上下文：按已知缓存纪元跳过前缀比较。
        self._auditor.accept_next_epoch("compaction")
        return SummaryResult(
            f"[SUMMARY {self.calls}] deterministic compaction "
            f"({len(messages)} folded turns)",
            SCHEMA_STATUS_SOFT_FALLBACK)


def _load_window(session_store: FileSessionStore,
                 ctx: ContextManager) -> dict:
    """生产窗口加载：最近 durable window checkpoint + tail（不读全量）。"""
    latest = int(ctx.events[-1].seq) if ctx.events else 0
    loaded = session_store.load_window_at(_SESSION_ID, latest)
    if loaded is None:
        raise RuntimeError("窗口加载失败：会话事件不存在")
    return loaded


def main() -> int:
    ap = argparse.ArgumentParser(description="生产压缩/窗口长跑压测")
    ap.add_argument("--turns", type=int, default=300,
                    help="轮次（默认 300；L3 用 3000）")
    ap.add_argument("--progress-every", type=int, default=500,
                    help="终端摘要间隔（默认 500 轮）")
    ap.add_argument("--max-tokens", type=int, default=48_000,
                    help="生产压缩窗口（默认 48k；驱动真实 80%% 硬阈值）")
    ap.add_argument("--max-rss-mb", type=float, default=240.0,
                    help="RSS 峰值预算（MB）")
    ap.add_argument("--max-rss-per-turn-mb", type=float, default=0.06,
                    help="1000 轮后每回合 RSS 斜率上限（MB/turn）")
    ap.add_argument("--memory-profile", action="store_true",
                    help="每 500 轮记录 tracemalloc/容器大小（诊断用）")
    ap.add_argument("--report", type=Path, default=None,
                    help="JSON 报告路径（默认 .tmp/scratch/ 下，经 scripts.scratch）")
    args = ap.parse_args()
    if args.report is None:
        from deeparche.scripts.scratch import scratch_dir  # noqa: E402
        args.report = scratch_dir("soak_test") / "soak_test_report.json"
    turns = max(1, int(args.turns))

    audit = PrefixAuditor(lightweight=turns > 500)
    summarizer = DeterministicSummarizer(audit)
    compaction = CompactionPolicy(
        max_tokens=int(args.max_tokens),
        summarizer=summarizer,
    )

    scratch_root = args.report.parent
    scratch_root.mkdir(parents=True, exist_ok=True)
    work = tempfile.TemporaryDirectory(prefix="live_window_",
                                       dir=str(scratch_root))
    session_store = FileSessionStore(Path(work.name) / "sessions")
    journal = EventJournal(session_store.sessions_dir, _SESSION_ID)
    ctx = ContextManager(_SYSTEM)
    ctx.attach_event_journal(journal)
    ctx.ensure_epoch(_SYSTEM, [])

    provider = MockProvider(harness_response, audit)
    provider.usage_fn = _estimate_input_tokens
    loop = make_loop_with_context(ctx, provider, compaction=compaction,
                                  truncate_limit=0)
    provider.loop_ref = loop
    log: list[dict] = []

    latencies: dict[str, float] = {}
    rss_peak = 0.0
    rss_samples: list[tuple[int, float]] = []
    memory: list[dict] = []
    resumes = {"windowed": 0, "full": 0}
    max_live_events = 0
    max_live_turns = 0
    max_window_events = 0
    if args.memory_profile:
        tracemalloc.start()
    t_start = time.perf_counter()

    for i in range(1, turns + 1):
        big = (i % 17 == 0)
        inject = (i % 29 == 0)
        cause = "normal"
        if i % _RESUME_EVERY == 0 and i < turns:
            ctx.flush_event_journal()
            loaded = _load_window(session_store, ctx)
            ledger = ctx.export_usage()
            if loaded.get("windowed"):
                new_ctx = ContextManager.from_window(
                    _SYSTEM, loaded["events"],
                    ContextWindowCheckpoint.from_dict(loaded["context_window"]),
                    usage_ledger=ledger,
                    archive=loaded["event_archive"])
                resumes["windowed"] += 1
            else:
                # 生产 fixture 不允许退回 from_events 全量：窗口配置/触发
                # 必须保证 resume 时有 durable checkpoint（fixture 失败可见）。
                resumes["full"] += 1
                raise RuntimeError(
                    "resume 未产生 durable window checkpoint——"
                    "拒绝 from_events 全量重载（生产 fixture 必须窗口化）")
            journal.close()
            journal = EventJournal(session_store.sessions_dir, _SESSION_ID)
            new_ctx.attach_event_journal(journal, sync=False)
            log.clear()
            ctx = new_ctx
            loop = make_loop_with_context(ctx, provider,
                                          compaction=compaction,
                                          truncate_limit=0)
            provider.loop_ref = loop
            cause = "resume"

        run_user(loop, provider, log, f"u{i}",
                 cause=cause,
                 tool_args={"big": big, "inject": inject})
        if i % 37 == 0:
            flush_turn_boundary(
                background_runner=FakeBackground([f"BOUNDARY-{i}"]),
                context=ctx, messages_log=log, components=None)

        # messages_log 每轮 = 当前展示尾页（事件收缩后必须同步收缩）。
        from deeparche.product.orch.transcript_view import refresh_messages_log
        refresh_messages_log(ctx, log)

        live_events = len(ctx.events)
        live_turns = len(ctx.turns)
        max_live_events = max(max_live_events, live_events)
        max_live_turns = max(max_live_turns, live_turns)
        window = ctx.context_window
        if window is not None:
            max_window_events = max(max_window_events, len(window.event_ids))
        rss = _rss_mb()
        if rss > rss_peak:
            rss_peak = rss
        if i in _MILESTONES or i == turns:
            latencies[str(i)] = _project_ms(ctx)

        if args.memory_profile and (i % 500 == 0 or i == turns):
            gc.collect()
            cache = getattr(ctx, "_transcript_cache", None)
            snap = tracemalloc.take_snapshot()
            stats = snap.filter_traces((
                tracemalloc.Filter(True, "*deeparche*"),)
            ).statistics("lineno")[:10]
            memory.append({
                "turn": i,
                "rss_mb": round(rss, 1),
                "traced_current_mb": round(
                    tracemalloc.get_traced_memory()[0] / 1048576, 2),
                "traced_peak_mb": round(
                    tracemalloc.get_traced_memory()[1] / 1048576, 2),
                "containers": {
                    "events": live_events,
                    "turns": live_turns,
                    "messages_log": len(log),
                    "cache_raw": len(getattr(cache, "_raw_events", [])),
                    "cache_records": len(getattr(cache, "_records", [])),
                },
                "top": [str(s) for s in stats],
            })

        if i % 500 == 0 or i == turns:
            rss_samples.append((i, round(rss, 1)))
        if i % max(1, args.progress_every) == 0 or i == turns:
            elapsed = time.perf_counter() - t_start
            summaries = summarizer.calls
            print(f"[live-soak] {i}/{turns} 轮  {elapsed:7.1f}s  "
                  f"RSS={rss:7.1f}MB  live_events={live_events}  "
                  f"summaries={summaries}  breaks={len(audit.breaks)}",
                  flush=True)

    elapsed = time.perf_counter() - t_start
    ctx.flush_event_journal()
    journal_events = sum(1 for _ in journal.iter_events())
    journal.close()
    # 机械 RSS 预算：峰值 + 1000 轮后的最大 500 轮斜率（阈值不因本次运行调整）。
    rss_slope: float | None = None
    max_window_slope: float | None = None
    if turns >= 1000:
        base = next(((t, r) for t, r in rss_samples if t >= 1000), None)
        if base is not None and turns > base[0]:
            rss_slope = (rss_samples[-1][1] - base[1]) / (turns - base[0])
        window_slopes = []
        for (t0, r0), (t1, r1) in zip(rss_samples, rss_samples[1:]):
            if t0 >= 1000 and t1 > t0:
                window_slopes.append((r1 - r0) / (t1 - t0))
        if window_slopes:
            max_window_slope = max(window_slopes)
    peak_ok = rss_peak <= float(args.max_rss_mb)
    slope_ok = (rss_slope is None
                or (rss_slope <= float(args.max_rss_per_turn_mb)
                    and (max_window_slope is None
                         or max_window_slope <= float(args.max_rss_per_turn_mb))))
    memory_ok = peak_ok and slope_ok
    memory_guard = {
        "max_rss_mb": float(args.max_rss_mb),
        "max_rss_per_turn_mb": float(args.max_rss_per_turn_mb),
        "rss_peak_mb": round(rss_peak, 1),
        "rss_slope_mb_per_turn": (round(rss_slope, 5)
                                  if rss_slope is not None else None),
        "max_window_slope_mb_per_turn": (round(max_window_slope, 5)
                                         if max_window_slope is not None
                                         else None),
        "peak_ok": peak_ok,
        "slope_ok": slope_ok,
        "passed": memory_ok,
    }
    report = {
        "turns": turns,
        "requests": audit.count,
        "messages_log": len(log),
        "context_turns": len(ctx.turns),
        "live_events": len(ctx.events),
        "journal_events": journal_events,
        "prefix_breaks": len(audit.breaks),
        "breaks_by_cause": audit.summary(),
        "projection_ms": latencies,
        "rss_peak_mb": round(rss_peak, 1),
        "rss_samples": rss_samples,
        "memory_guard": memory_guard,
        "compaction": {
            "max_tokens": int(args.max_tokens),
            "summaries": summarizer.calls,
            "resumes": dict(resumes),
            "max_live_events": max_live_events,
            "max_live_turns": max_live_turns,
            "max_window_events": max_window_events,
            "journal_is_truth": True,
        },
        "elapsed_s": round(elapsed, 2),
        "turns_per_s": round(turns / elapsed, 2) if elapsed else None,
        "lightweight_audit": audit.lightweight,
    }
    if memory:
        report["memory_profile"] = memory
        tracemalloc.stop()
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2),
                           encoding="utf-8")
    work.cleanup()

    print(f"\n[live-soak] 完成：turns={turns} requests={audit.count} "
          f"breaks={len(audit.breaks)} rss_peak={rss_peak:.1f}MB "
          f"summaries={summarizer.calls} resumes={resumes} "
          f"elapsed={elapsed:.1f}s")
    print(f"[live-soak] projection_ms={latencies}")
    print(f"[live-soak] max_live_events={max_live_events} "
          f"max_live_turns={max_live_turns} "
          f"max_window_events={max_window_events} "
          f"journal_events={journal_events}")
    print(f"[live-soak] memory_guard={memory_guard}")
    print(f"[live-soak] report={args.report}")
    if audit.breaks:
        print("\n前 10 个断裂点：")
        for b in audit.breaks[:10]:
            print(b.line())
    if not peak_ok:
        print(f"\n❌ RELEASE BLOCKER：RSS 峰值 {rss_peak:.1f}MB > "
              f"{args.max_rss_mb:.1f}MB")
    if not slope_ok:
        print(f"\n❌ RELEASE BLOCKER：RSS 斜率 slope={rss_slope} / "
              f"max_window={max_window_slope} > "
              f"{args.max_rss_per_turn_mb} MB/turn")
    if resumes["full"]:
        print(f"\n❌ FIXTURE FAILURE：{resumes['full']} 次 resume 未使用 "
              "window checkpoint（不得退回 from_events 全量）")
    if ctx.context_window is None:
        print("\n❌ FIXTURE FAILURE：运行结束时不存在 durable 模型窗口")
    # 明确退出码：断裂 / memory guard / 窗口化 resume 失败 = 红
    return 1 if (audit.breaks or not memory_ok
                 or resumes["full"]
                 or ctx.context_window is None) else 0


if __name__ == "__main__":
    raise SystemExit(main())
