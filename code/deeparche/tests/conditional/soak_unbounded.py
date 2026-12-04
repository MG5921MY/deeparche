#!/usr/bin/env python3
"""无压缩/无 evict 长跑（诊断 only——**不是** L3/发布门禁）。

用途：记录“如果完全不压缩”的上下文/RSS 增长趋势，作为 Phase 5b 热窗口
收益的对照；不设置通过阈值、不参与发布判定。生产长跑门禁是
`stress_300.py`（生产 compaction + durable window + 热事件 evict）。

输出：JSON 报告（默认 `.tmp/soak_test/soak_unbounded_report.json`）。
运行（仓库根）：
    python code/deeparche/tests/conditional/soak_unbounded.py
    python code/deeparche/tests/conditional/soak_unbounded.py --turns 500
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from pathlib import Path

_REPO = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(_REPO / "code"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]
                       / "support" / "cache_p0"))

from deeparche.core.context import ContextManager  # noqa: E402
from deeparche.tests.support.cache_p0.harness import (  # noqa: E402
    FakeBackground, make_loop, run_user,
)
from deeparche.product.orch.turn_boundary import flush_turn_boundary  # noqa: E402
from mock_provider import PrefixAuditor  # noqa: E402


def _rss_mb() -> float:
    try:
        import psutil
        return psutil.Process().memory_info().rss / (1024 * 1024)
    except Exception:  # noqa: BLE001
        return -1.0


def _project_ms(ctx: ContextManager, repeats: int = 2) -> float:
    samples = []
    for _ in range(repeats):
        t0 = time.perf_counter()
        ctx.build_request(mark_sent=False)
        samples.append((time.perf_counter() - t0) * 1000.0)
    return round(statistics.median(samples), 3)


def main() -> int:
    ap = argparse.ArgumentParser(description="无压缩长跑诊断（非门禁）")
    ap.add_argument("--turns", type=int, default=500, help="轮次（默认 500）")
    ap.add_argument("--progress-every", type=int, default=100,
                    help="终端摘要间隔（默认 100 轮）")
    ap.add_argument("--report", type=Path, default=None,
                    help="JSON 报告路径（默认 .tmp/scratch/ 下，经 scripts.scratch）")
    args = ap.parse_args()
    if args.report is None:
        from deeparche.scripts.scratch import scratch_dir  # noqa: E402
        args.report = (scratch_dir("soak_test")
                       / "soak_unbounded_report.json")
    turns = max(1, int(args.turns))

    audit = PrefixAuditor(lightweight=turns > 500)
    # 无压缩：策略显式不存在（loop.compaction=None），事件/上下文全量增长。
    loop, ctx, provider, log = make_loop(
        audit, compaction=None, truncate_limit=0)

    rss_samples: list[tuple[int, float]] = []
    rss_peak = 0.0
    projection_ms: dict[str, float] = {}
    t_start = time.perf_counter()

    for i in range(1, turns + 1):
        big = (i % 17 == 0)
        run_user(loop, provider, log, f"u{i}",
                 tool_args={"big": big, "inject": False})
        if i % 37 == 0:
            flush_turn_boundary(
                background_runner=FakeBackground([f"BOUNDARY-{i}"]),
                context=ctx, messages_log=log, components=None)
        from deeparche.product.orch.transcript_view import refresh_messages_log
        refresh_messages_log(ctx, log)
        rss = _rss_mb()
        rss_peak = max(rss_peak, rss)
        if i % 50 == 0 or i == turns:
            rss_samples.append((i, round(rss, 1)))
        if i in (100, turns):
            projection_ms[str(i)] = _project_ms(ctx)
        if i % max(1, args.progress_every) == 0 or i == turns:
            elapsed = time.perf_counter() - t_start
            print(f"[unbounded] {i}/{turns} 轮  {elapsed:7.1f}s  "
                  f"RSS={rss:7.1f}MB  events={len(ctx.events)}  "
                  f"turns={len(ctx.turns)}  messages_log={len(log)}",
                  flush=True)

    elapsed = time.perf_counter() - t_start
    rss_slope: float | None = None
    base = next(((t, r) for t, r in rss_samples if t >= 100), None)
    if base is not None and turns > base[0]:
        rss_slope = (rss_samples[-1][1] - base[1]) / (turns - base[0])
    report = {
        "gate": False,
        "note": ("诊断 only：无压缩/无 evict 长跑，记录增长趋势；"
                 "不是 L3/发布门禁（生产门禁见 stress_300.py）"),
        "turns": turns,
        "requests": audit.count,
        "events": len(ctx.events),
        "context_turns": len(ctx.turns),
        "messages_log": len(log),
        "rss_peak_mb": round(rss_peak, 1),
        "rss_slope_mb_per_turn": (round(rss_slope, 5)
                                  if rss_slope is not None else None),
        "rss_samples": rss_samples,
        "projection_ms": projection_ms,
        "prefix_breaks": len(audit.breaks),
        "lightweight_audit": audit.lightweight,
        "elapsed_s": round(elapsed, 2),
    }
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2),
                           encoding="utf-8")
    print(f"\n[unbounded] 完成（诊断 only，非门禁）：turns={turns} "
          f"events={len(ctx.events)} rss_peak={rss_peak:.1f}MB "
          f"slope={rss_slope} elapsed={elapsed:.1f}s")
    print(f"[unbounded] report={args.report}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
