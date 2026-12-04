"""recovery_bench_3000 —— 3000 轮毒化 recovery 压测（0.45.6 Phase 3）。

不纳入 L1；发布前审计项。构造 clean + duplicate + unknown/orphan 混合历史，
测量 recovery wall time / peak memory / report 数量 / build_request 结果。
"""

from __future__ import annotations

import argparse
import json
import time
import tracemalloc
from pathlib import Path
import sys

_CODE = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_CODE))

from deeparche.core.context import ContextManager  # noqa: E402
from deeparche.core.types import Part, Turn  # noqa: E402


def _user(n: int) -> Turn:
    return Turn(role="user", parts=[Part(type="text", text=f"u{n}")])


def _assistant(n: int) -> Turn:
    return Turn(role="assistant", parts=[Part(
        type="tool_call", tool_call_id=f"c{n}", tool_name="t",
        tool_arguments={})])


def _tool(n: int, text: str = "ok") -> Turn:
    return Turn(role="tool", parts=[Part(
        type="tool_result", tool_call_id=f"c{n}", tool_name="t",
        tool_result=text)])


def build_turns(total: int = 3000) -> list[Turn]:
    """构造约 total turns：clean + duplicate + unknown/orphan 混合。"""
    turns: list[Turn] = []
    n = 0
    # 600 clean 批次 = 1800 turns
    for _ in range(600):
        turns.extend([_user(n), _assistant(n), _tool(n)])
        n += 1
    # 200 duplicate 批次 = 800 turns（assistant + 两条同 id）
    for _ in range(200):
        turns.extend([_user(n), _assistant(n), _tool(n),
                      _tool(n, "duplicate")])
        n += 1
    # 100 mixed known/unknown 批次 = 400 turns（tool turn 含 c+orphan）
    for _ in range(100):
        turns.extend([
            _user(n), _assistant(n),
            Turn(role="tool", parts=[
                Part(type="tool_result", tool_call_id=f"c{n}",
                     tool_name="t", tool_result="known"),
                Part(type="tool_result", tool_call_id=f"cx{n}",
                     tool_name="x", tool_result="orphan"),
            ]),
            _user(n),
        ])
        n += 1
    return turns[:total]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--turns", type=int, default=3000)
    ap.add_argument("--json", default="")
    ap.add_argument("--max-seconds", type=float, default=10.0)
    ap.add_argument("--max-mb", type=float, default=256.0)
    args = ap.parse_args()

    turns = build_turns(args.turns)
    ctx = ContextManager("SYS")
    ctx.reset_with_turns(turns)
    tracemalloc.start()
    start = time.perf_counter()
    reports = ctx.recover_interrupted_turn()
    elapsed = time.perf_counter() - start
    _current, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    ctx.build_request()
    peak_mb = peak / (1024 * 1024)
    actions: dict[str, int] = {}
    for report in reports:
        actions[report["action"]] = actions.get(report["action"], 0) + 1
    ok = elapsed < args.max_seconds and peak_mb < args.max_mb
    data = {
        "turns": len(turns),
        "events": len(ctx.events),
        "recovery_reports": len(reports),
        "actions": actions,
        "recovery_s": round(elapsed, 4),
        "peak_mb": round(peak_mb, 2),
        "max_seconds": args.max_seconds,
        "max_mb": args.max_mb,
        "build_ok": True,
        "passed": ok,
    }
    print(json.dumps(data, ensure_ascii=False, indent=2))
    if args.json:
        Path(args.json).write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
