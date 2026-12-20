#!/usr/bin/env python3
"""SQLite 会话存储基准（PLAN-000446 Phase 2 / OUT-000704）。

合成一个 G 级大事件窗口化会话 + 一批小会话，测量：
- `session.list`：只读 session.meta.json（不打开 session.db）；
- `load_window`：窗口索引 + 展示尾页（不随历史线性增长）；
- `load_window_at` / `recover_window`：同一索引/窗口路径。

真实 96e 会话迁移基准属于 Phase 3（本脚本只用合成会话，不读用户数据）。

运行：
    python code/deeparche/tests/conditional/sqlite_session_bench.py
    python ... --events 3000 --payload-kb 128 --sessions 200 --keep
"""

from __future__ import annotations

import argparse
import statistics
import sys
import tempfile
import time
from pathlib import Path
from uuid import uuid4

code_dir = Path(__file__).parent.parent.parent.parent
sys.path.insert(0, str(code_dir))

from deeparche.orch.sqlite_session import (  # noqa: E402
    DB_FILENAME,
    META_FILENAME,
    SqliteSessionStore,
)

TS = "2026-12-15T00:00:00Z"
BATCH = 200


def _turn_event(seq: int, role: str, text: str, event_id: str) -> dict:
    return {
        "event_id": event_id,
        "seq": seq,
        "kind": "turn",
        "payload": {"turn": {
            "role": role, "event_id": event_id,
            "parts": [{"type": "text", "text": text}],
        }},
        "ts": TS,
    }


def _epoch(seq: int, system: str) -> dict:
    return {"event_id": f"bench-epoch-{uuid4().hex[:8]}", "seq": seq,
            "kind": "epoch", "payload": {"system": system}, "ts": TS}


def _build_big_session(store: SqliteSessionStore, *, events: int,
                       payload_kb: int) -> str:
    sid = "bench-big"
    text = "x" * max(1, payload_kb) * 1024
    journal = store.open_journal(sid)
    try:
        journal.append(_epoch(1, "BENCH-SYS"))
        seq = 2
        last_user_id = ""
        last_assistant_id = ""
        batch: list[dict] = []
        while seq <= events:
            role = "user" if seq % 2 == 0 else "assistant"
            eid = f"bench-{seq:07d}"
            batch.append(_turn_event(seq, role, text, eid))
            if role == "user":
                last_user_id = eid
            else:
                last_assistant_id = eid
            seq += 1
            if len(batch) >= BATCH:
                journal.append_many(batch)
                batch = []
        if batch:
            journal.append_many(batch)
        summary_seq = seq
        summary_id = f"bench-window-{summary_seq:07d}"
        window = {
            "window_id": f"w-{summary_id}",
            "from_seq": max(1, summary_seq - 10),
            "through_seq": summary_seq,
            "summary_event_id": summary_id,
            "retained_tail_start_id": last_user_id,
            "pinned_event_ids": [],
            "prefix_event_ids": [],
            "window_event_ids": [summary_id, last_user_id,
                                 last_assistant_id],
            "reason": "compaction",
            "index": 1,
            "summary": "bench summary",
        }
        journal.append({"event_id": summary_id, "seq": summary_seq,
                        "kind": "sys_compaction", "payload": window,
                        "ts": TS})
    finally:
        journal.close()
    store.save_index(
        sid, name="bench-big", system_prompt="BENCH-SYS",
        cost_data={"schema": 2, "total": {"input_tokens": 1,
                                          "output_tokens": 1}},
        checkpoint={}, message_count=events - 1, count_is_estimate=False)
    return sid


def _build_small_sessions(store: SqliteSessionStore, count: int) -> None:
    text = "small"
    for idx in range(count):
        sid = f"bench-small-{idx:04d}"
        journal = store.open_journal(sid)
        try:
            journal.append(_epoch(1, "SYS"))
            journal.append(_turn_event(2, "user", text,
                                       f"small-{idx}-u"))
            journal.append(_turn_event(3, "assistant", text,
                                       f"small-{idx}-a"))
        finally:
            journal.close()
        store.save_index(
            sid, name="", system_prompt="SYS",
            cost_data={"schema": 2}, checkpoint={},
            message_count=2, count_is_estimate=False)


def _timed(fn, rounds: int = 5) -> float:
    samples = []
    for _ in range(rounds):
        start = time.perf_counter()
        fn()
        samples.append((time.perf_counter() - start) * 1000.0)
    return statistics.median(samples)


def main() -> int:
    parser = argparse.ArgumentParser(description="SQLite 会话 load/list 基准")
    parser.add_argument("--events", type=int, default=3000,
                        help="大会话事件数（默认 3000）")
    parser.add_argument("--payload-kb", type=int, default=128,
                        help="每个 turn 文本 KB（默认 128）")
    parser.add_argument("--sessions", type=int, default=200,
                        help="额外小会话数（list 基准，默认 200）")
    parser.add_argument("--rounds", type=int, default=5)
    parser.add_argument("--keep", action="store_true",
                        help="保留临时目录（打印路径）")
    args = parser.parse_args()

    tmp = tempfile.TemporaryDirectory(prefix="deeparche_sqlite_bench_")
    root = Path(tmp.name)
    store = SqliteSessionStore(root / "sessions")
    try:
        build_t0 = time.perf_counter()
        big_sid = _build_big_session(
            store, events=max(10, args.events),
            payload_kb=max(1, args.payload_kb))
        _build_small_sessions(store, max(0, args.sessions))
        build_s = time.perf_counter() - build_t0

        db_path = store.sessions_dir / big_sid / DB_FILENAME
        meta_path = store.sessions_dir / big_sid / META_FILENAME
        db_mb = db_path.stat().st_size / (1024 * 1024)
        meta_bytes = meta_path.stat().st_size

        list_ms = _timed(store.list_sessions, args.rounds)

        def _load_window() -> None:
            loaded = store.load_window(big_sid)
            assert loaded is not None, "大会话必须可加载"
            assert loaded["windowed"] is True
            assert len(loaded["events"]) <= 6, len(loaded["events"])
            assert 0 < len(loaded["transcript"]) <= 200, (
                len(loaded["transcript"]))
            loaded["event_archive"].close()

        load_ms = _timed(_load_window, args.rounds)

        max_seq = args.events + 1

        def _load_at() -> None:
            loaded = store.load_window_at(big_sid, max_seq)
            assert loaded is not None
            loaded["event_archive"].close()

        load_at_ms = _timed(_load_at, args.rounds)

        def _recover() -> None:
            loaded = store.recover_window(big_sid)
            assert loaded is not None
            assert loaded["windowed"] is True
            loaded["event_archive"].close()

        recover_ms = _timed(_recover, args.rounds)

        print("SQLite 会话基准（合成会话——真实 96e 迁移基准留 Phase 3）")
        print(f"- 事件数: {args.events}（turn 文本 {args.payload_kb} KB/条）")
        print(f"- session.db: {db_mb:.1f} MB；session.meta.json: "
              f"{meta_bytes} B；构建设置耗时: {build_s:.2f}s")
        print(f"- 小会话数: {args.sessions}（list 基准）")
        print(f"- session.list（{args.rounds} 次中位数）: {list_ms:.2f} ms")
        print(f"- load_window（窗口+展示尾页）: {load_ms:.2f} ms")
        print(f"- load_window_at: {load_at_ms:.2f} ms")
        print(f"- recover_window: {recover_ms:.2f} ms")
        assert meta_bytes < 2048, "meta cache 必须固定小体积"
        assert db_mb >= 1.0, "合成会话应产生大 DB"
        if args.keep:
            keep_dir = Path(tempfile.mkdtemp(prefix="deeparche_sqlite_bench_keep_"))
            import shutil
            shutil.copytree(root, keep_dir / "sessions")
            print(f"- 保留目录: {keep_dir}")
        return 0
    finally:
        store.close()
        if not args.keep:
            tmp.cleanup()


if __name__ == "__main__":
    raise SystemExit(main())
