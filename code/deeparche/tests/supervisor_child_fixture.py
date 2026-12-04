"""P6.2 supervisor 测试用 child：可选 heartbeat/crash/hang。"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path


def _args():
    mode = sys.argv[1] if len(sys.argv) > 1 else "normal"
    state = sys.argv[2] if len(sys.argv) > 2 else ""
    return mode, state


def _count(state: str) -> int:
    try:
        with open(state, encoding="utf-8") as fh:
            return int(json.load(fh).get("count", 0))
    except Exception:  # noqa: BLE001
        return 0


def _write(state: str, **kw) -> None:
    if not state:
        return
    try:
        with open(state, "w", encoding="utf-8") as fh:
            json.dump(kw, fh, ensure_ascii=False)
    except OSError:
        pass


def _write_starting() -> None:
    """不导入 deeparche 也先写 starting 心跳（模拟入口已活、装配未 ready）。"""
    path = os.environ.get("DACH_SUPERVISOR_HEARTBEAT", "")
    if not path:
        return
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({
        "pid": os.getpid(), "session_id": "sid-supervised",
        "phase": "starting", "ts": time.time(),
    }), encoding="utf-8")


def main() -> int:
    mode, state = _args()
    if mode == "startup_hang":
        _write_starting()
        time.sleep(3)
        return 0
    if mode == "slow_start":
        _write_starting()
    from deeparche.orch.supervisor import Heartbeat
    hb = Heartbeat.from_env("sid-supervised")
    if mode in ("normal", "long", "crash", "crash_once"):
        if hb is not None:
            hb.interval_s = 0.05
            hb.start()
    if mode == "slow_start":
        hb = Heartbeat.from_env("sid-supervised", phase="starting")
        if hb is not None:
            hb.interval_s = 0.05
            hb.start()
        time.sleep(3.0)
        if hb is not None:
            hb.mark_ready()
        time.sleep(0.2)
        if hb is not None:
            hb.stop()
        return 0
    if mode == "no_heartbeat":
        time.sleep(3)
        return 0
    if mode == "resume_env":
        _write(state, session=os.environ.get("DACH_SUPERVISOR_SESSION_ID", ""),
               heartbeat=os.environ.get("DACH_SUPERVISOR_HEARTBEAT", ""),
               cancel=os.environ.get("DACH_SUPERVISOR_CANCEL", ""))
        return 0
    if mode == "crash":
        return 1
    if mode == "crash_once":
        n = _count(state) + 1
        _write(state, count=n, mode=mode)
        if n == 1:
            if hb is not None:
                hb.stop()
            return 1
        time.sleep(0.2)
        if hb is not None:
            hb.stop()
        return 0
    if mode == "hang":
        if hb is not None:
            hb.beat()
            hb.stop()
        time.sleep(30)
        return 0
    if mode == "long":
        time.sleep(0.8)
        if hb is not None:
            hb.stop()
        return 0
    time.sleep(0.2)
    if hb is not None:
        hb.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
