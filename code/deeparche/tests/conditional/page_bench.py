#!/usr/bin/env python3
"""Page/index/窗口加载诊断（不加入 L1 硬门禁）。

- 50k 事件 page/index 读放大；
- 150/300/600/1200 轮窗口会话：load_window / TranscriptWindow.tail 实测，
  并统计 get_event 调用次数（P1-4：坐标映射后应为 0，不随回合放大）。
"""

from __future__ import annotations

import json
import statistics
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent))


def _event(seq: int) -> dict:
    return {"event_id": f"e{seq}", "seq": seq, "kind": "turn", "ts": "t",
            "payload": {"turn": {"role": "user",
                                 "parts": [{"type": "text", "text": "x" * 8}]}}}


def _page_bench() -> dict:
    from deeparche.orch.event_journal import EventJournal
    with tempfile.TemporaryDirectory(prefix="pagebench_") as td:
        root = Path(td)
        s = root / "s"
        s.mkdir()
        with open(s / "events.jsonl", "w", encoding="utf-8") as fh:
            for i in range(1, 50001):
                fh.write(json.dumps(_event(i), ensure_ascii=False) + "\n")
        j = EventJournal(root, "s")
        t0 = time.perf_counter()
        j.rebuild_index()
        build_ms = (time.perf_counter() - t0) * 1000
        before, after = [], []
        for i in range(100):
            seq = 1000 + i * 400
            t = time.perf_counter()
            j.page_before(seq, 100)
            before.append((time.perf_counter() - t) * 1000)
            t = time.perf_counter()
            j.page_after(seq, 100)
            after.append((time.perf_counter() - t) * 1000)

        def p95(xs):
            return sorted(xs)[max(0, int(len(xs) * 0.95) - 1)]

        return {
            "events": 50000,
            "index_build_ms": round(build_ms, 2),
            "before_p50_ms": round(statistics.median(before), 3),
            "before_p95_ms": round(p95(before), 3),
            "after_p50_ms": round(statistics.median(after), 3),
            "after_p95_ms": round(p95(after), 3),
        }


def _build_window_session(root: Path, sid: str, turns: int) -> int:
    """构造真实窗口会话（每轮 user/assistant + 2 条 turn_meta）。

    写路径 `critical=False`（只测读性能；事件内容与生产一致）。
    返回事件数。
    """
    from deeparche.core.context import ContextManager
    from deeparche.core.types import Part, Turn
    from deeparche.orch.event_journal import EventJournal

    ctx = ContextManager("SYS")
    journal = EventJournal(root, sid)
    ctx.attach_event_journal(journal)
    ctx.ensure_epoch("SYS", [])
    user_ids: list[str] = []
    for i in range(turns):
        ctx.add_user(f"u{i}", critical=False)
        user_ids.append(str(ctx.turns[-1].event_id))
        ctx.append_control("sys_turn_meta", {
            "target_event_id": user_ids[-1], "duration_ms": i % 100,
        }, critical=False)
        assistant = ctx.add_assistant(
            Turn(role="assistant",
                 parts=[Part(type="text", text=f"a{i}")]),
            critical=False)
        ctx.append_control("sys_turn_meta", {
            "target_event_id": assistant.event_id, "duration_ms": i % 100,
        }, critical=False)
    ctx.apply_compaction({
        "summary": "SUM", "source": "model", "index": 1,
        "tail_start_id": user_ids[turns // 2],
        "pinned_ids": [], "prefix_ids": [],
    })
    ctx.flush_event_journal()
    events = sum(1 for _ in journal.iter_events())
    journal.close()
    return events


def _window_bench(turns_values: list[int]) -> list[dict]:
    from deeparche.orch.event_journal import EventJournal
    from deeparche.orch.session import FileSessionStore
    from deeparche.product.orch.transcript_view import TranscriptWindow

    out: list[dict] = []
    with tempfile.TemporaryDirectory(prefix="windowbench_") as td:
        root = Path(td) / "sessions"
        for turns in turns_values:
            sid = f"w{turns}"
            events = _build_window_session(root, sid, turns)
            store = FileSessionStore(root)

            calls = [0]
            original = EventJournal.get_event

            def _counting(self, event_id):
                calls[0] += 1
                return original(self, event_id)

            EventJournal.get_event = _counting
            try:
                t0 = time.perf_counter()
                loaded = store.load_window(sid)
                load_ms = (time.perf_counter() - t0) * 1000
                load_calls = calls[0]
                assert loaded is not None and loaded["windowed"] is True
                assert loaded["transcript"], "load_window 尾页为空"

                journal = EventJournal(root, sid, read_only=True)
                window = TranscriptWindow(journal, page_events=100)
                calls[0] = 0
                t0 = time.perf_counter()
                tail = window.tail()
                tail_ms = (time.perf_counter() - t0) * 1000
                tail_calls = calls[0]
                assert tail.records, "TranscriptWindow.tail 为空"
                journal.close()
            finally:
                EventJournal.get_event = original

            out.append({
                "turns": turns,
                "events": events,
                "load_window_ms": round(load_ms, 2),
                "load_window_get_event": load_calls,
                "tail_ms": round(tail_ms, 2),
                "tail_get_event": tail_calls,
                "tail_records": len(tail.records),
            })
    return out


def main() -> int:
    result = _page_bench()
    result["window_load"] = _window_bench([150, 300, 600, 1200])
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
