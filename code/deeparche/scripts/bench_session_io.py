#!/usr/bin/env python3
"""超长会话 I/O 基线度量（2026-09-29——LS-1 实施准备）。

用途（为什么先测量）：
- 「极其高效」必须有**可量化基线**与**回归阈值**，否则改造无法自证；
- 度量点覆盖设计文档里的风险 R2（单 JSON 全量读写）：
  `save`（全量覆盖——写放大）· `load`（全量读 + JSON 解析）· WAL 追加。

用法：
  python scripts/bench_session_io.py --messages 10000 --work-dir .tmp/bench_ws
  python scripts/bench_session_io.py --sweep --work-dir .tmp/bench_ws   # 1k/5k/10k/20k

输出：stdout 表格 + `--json <path>` 落盘（供记录/回归对比）。

零依赖（stdlib only）；不进 wheel（scripts 属开发面）。
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from deeparche.orch.session import FileSessionStore

# 单条工具输出的典型体量（真实会话里工具结果常占大头）
TOOL_OUT_BYTES = 1500
ASSISTANT_BYTES = 700
USER_BYTES = 120


def _mk_messages(n: int) -> list[dict]:
    """合成 N 条消息（user/assistant/tool 交替——贴近真实回合结构）。"""
    msgs: list[dict] = []
    ts = "2026-09-29T00:00:00Z"
    i = 0
    while len(msgs) < n:
        i += 1
        msgs.append({"role": "user", "ts": ts,
                     "content": f"第 {i} 轮请求：" + "需求描述 " * (USER_BYTES // 12)})
        if len(msgs) >= n:
            break
        msgs.append({"role": "assistant", "ts": ts,
                     "content": f"第 {i} 轮回复：" + "说明文本 " * (ASSISTANT_BYTES // 12),
                     "reasoning": "思考 " * 40})
        if len(msgs) >= n:
            break
        msgs.append({"role": "tool", "ts": ts, "name": "file_read",
                     "content": f"第 {i} 轮工具输出：" + "x" * TOOL_OUT_BYTES})
    return msgs[:n]


def _timed(fn, repeat: int = 3) -> float:
    """毫秒（取中位数——避免单次抖动）。"""
    samples = []
    for _ in range(repeat):
        t0 = time.perf_counter()
        fn()
        samples.append((time.perf_counter() - t0) * 1000.0)
    return round(statistics.median(samples), 2)


def _context_for(msgs: list[dict], system: str):
    """消息 → Context（仅 I/O 基准：user/tool 按输入近似，assistant 为轮）。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.types import Part, Turn
    ctx = ContextManager(system)
    for m in msgs:
        text = str(m.get("content") or "")
        if str(m.get("role") or "") == "assistant":
            ctx.add_assistant(Turn(role="assistant",
                                   parts=[Part(type="text", text=text)]))
        else:
            ctx.add_user(text)
    return ctx


def measure(n: int, work_dir: Path) -> dict:
    """P4 2026-10-22：事件真源 I/O 基线（events.jsonl + session.json）。"""
    from deeparche.orch.event_journal import EventJournal, events_path
    store = FileSessionStore(work_dir / ".deeparche" / "sessions")
    sid = f"bench{n}"
    msgs = _mk_messages(n)
    system = "system " * 200
    ctx = _context_for(msgs, system)
    journal = EventJournal(store.sessions_dir, sid)
    ctx.attach_event_journal(journal)
    ctx.ensure_epoch(system, [])
    ctx.flush_event_journal()
    store.save_index(sid, name=f"bench-{n}", system_prompt=system,
                     cost_data={"total": 1.0}, message_count=len(msgs),
                     count_is_estimate=False)
    ev_path = events_path(store.sessions_dir, sid)
    idx_path = ev_path.parent / "session.json"
    row: dict = {"messages": len(msgs)}
    row["events_bytes"] = ev_path.stat().st_size
    row["index_bytes"] = idx_path.stat().st_size
    row["total_bytes"] = row["events_bytes"] + row["index_bytes"]
    row["total_mb"] = round(row["total_bytes"] / 1048576, 2)

    # 读：load_window（resume 路径——窗口 + tail / 显式 UNBOUNDED）
    row["load_ms"] = _timed(lambda: store.load_window(sid))

    # 写：再来一回合（事件 append + 索引原子替换）
    def _append_turn():
        ctx.add_user("追加一轮")
        ctx.flush_event_journal()
        store.save_index(sid, name=f"bench-{n}", system_prompt=system,
                         cost_data={"total": 1.0},
                         message_count=len(msgs) + 1,
                         count_is_estimate=False)
    row["save_turn_ms"] = _timed(_append_turn, repeat=3)
    row["save_ms_per_1k_msgs"] = round(row["save_turn_ms"] / max(1, n / 1000), 3)

    # 追加一行 JSONL（事件日志追加形态——对照用）
    probe = ev_path.parent / "events.probe.jsonl"
    line = json.dumps({"kind": "turn", "payload": {"turn": {"role": "user"}}},
                      ensure_ascii=False) + "\n"

    def _append():
        with open(probe, "a", encoding="utf-8") as f:
            f.write(line)

    row["append_1msg_ms"] = _timed(_append, repeat=5)
    try:
        probe.unlink()
    except OSError:
        pass
    journal.close()
    return row


def main() -> int:
    ap = argparse.ArgumentParser(description="超长会话 I/O 基线")
    ap.add_argument("--messages", type=int, default=10000)
    ap.add_argument("--sweep", action="store_true", help="1k/5k/10k/20k 全扫")
    ap.add_argument("--work-dir", default=".tmp/bench_ws")
    ap.add_argument("--json", default="")
    args = ap.parse_args()

    work = Path(args.work_dir).resolve()
    work.mkdir(parents=True, exist_ok=True)
    sizes = [1000, 5000, 10000, 20000] if args.sweep else [args.messages]
    rows = [measure(n, work) for n in sizes]

    hdr = ("messages", "total_MB", "events_KB", "load_ms", "save_turn_ms",
           "save/1k_msgs", "append_1msg_ms")
    print(f"{hdr[0]:>9} {hdr[1]:>9} {hdr[2]:>10} {hdr[3]:>9} {hdr[4]:>13} "
          f"{hdr[5]:>13} {hdr[6]:>14}")
    for r in rows:
        print(f"{r['messages']:>9} {r['total_mb']:>9} "
              f"{r['events_bytes'] // 1024:>10} "
              f"{r['load_ms']:>9} {r['save_turn_ms']:>13} "
              f"{r['save_ms_per_1k_msgs']:>13} {r['append_1msg_ms']:>14}")
    if args.json:
        Path(args.json).write_text(json.dumps(rows, ensure_ascii=False, indent=2),
                                   encoding="utf-8")
        print(f"\n已写入 {args.json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
