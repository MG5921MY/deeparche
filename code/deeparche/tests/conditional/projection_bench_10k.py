"""10,000 事件冷启动投影基准（v0.41.0 封板 Gate——手动/发布专用）。

指标拆分：
- hydrate_ms：事件反序列化/冻结（信息性，不参与 50ms 判定）；
- project_ms：首次 build_request 的全量投影（硬门禁：median < 50ms，p95 < 80ms）。

运行（仓库根）：
    python code/deeparche/tests/conditional/projection_bench_10k.py --events 10000 --runs 5 \
      --json .tmp/release_smoke/projection_bench_10k.json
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

from deeparche.core.context import ContextManager  # noqa: E402
from deeparche.core.types import Part, Turn  # noqa: E402


def _build(events: int) -> list[dict]:
    if events % 2:
        raise SystemExit("--events 必须为偶数（user/assistant 成对）")
    ctx = ContextManager("SYS")
    for i in range(events // 2):
        ctx.add_user(f"问题 {i}")
        ctx.add_assistant(Turn(role="assistant", parts=[
            Part(type="text", text=f"回答 {i}")]))
    assert len(ctx.events) == events, (len(ctx.events), events)
    return [e.to_dict() for e in ctx.events]


def _p95(values: list[float]) -> float:
    ordered = sorted(values)
    idx = max(0, int(round(0.95 * (len(ordered) - 1))))
    return ordered[idx]


def main() -> int:
    ap = argparse.ArgumentParser(description="10k event cold projection benchmark")
    ap.add_argument("--events", type=int, default=10_000)
    ap.add_argument("--runs", type=int, default=5)
    ap.add_argument("--json", type=Path, default=None,
                    help="JSON 输出路径（默认 .tmp/scratch/ 下，经 scripts.scratch）")
    args = ap.parse_args()
    if args.json is None:
        from deeparche.scripts.scratch import scratch_dir  # noqa: E402
        args.json = (scratch_dir("release_smoke")
                     / "projection_bench_10k.json")
    if args.runs < 1:
        raise SystemExit("--runs 必须 >= 1")

    payload = _build(args.events)
    hydrate: list[float] = []
    project: list[float] = []
    for _ in range(args.runs):
        t0 = time.perf_counter_ns()
        ctx = ContextManager.from_events("SYS", payload)
        t1 = time.perf_counter_ns()
        view = ctx.build_request(mark_sent=False)
        t2 = time.perf_counter_ns()
        assert len(view.messages) == args.events + 1  # system + 每事件一条
        hydrate.append((t1 - t0) / 1e6)
        project.append((t2 - t1) / 1e6)

    result = {
        "events": args.events,
        "runs": args.runs,
        "hydrate_ms": {"median": round(statistics.median(hydrate), 3),
                       "min": round(min(hydrate), 3),
                       "max": round(max(hydrate), 3)},
        "project_ms": {"median": round(statistics.median(project), 3),
                       "p95": round(_p95(project), 3),
                       "min": round(min(project), 3),
                       "max": round(max(project), 3)},
        "gate": {"project_median_lt": 50.0, "project_p95_lt": 80.0},
    }
    result["passed"] = (result["project_ms"]["median"] < 50.0
                        and result["project_ms"]["p95"] < 80.0)
    args.json.parent.mkdir(parents=True, exist_ok=True)
    args.json.write_text(json.dumps(result, ensure_ascii=False, indent=2),
                         encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    print(f"\nJSON: {args.json}")
    if not result["passed"]:
        print("GATE FAILED：project median/p95 超阈值——禁止封板")
        return 1
    print("GATE PASSED：10k 冷启动投影达标")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
