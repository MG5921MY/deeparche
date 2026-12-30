#!/usr/bin/env python3
"""WSL/Linux 手动锁测试（**不纳入日常/CI，不跑全量**）。

用途：在 WSL 或其他 POSIX 环境独立验证 ``fcntl.flock`` 分支：
- 第二进程 acquire ⇒ session busy；
- 正常 release 后可 acquire；
- 进程 crash（os._exit，不 release）后 OS 自动释放；
- acquire 后读取到前一个 owner 写入的最新事件。

运行（WSL）：
    cd /mnt/e/.../deeparche
    PYTHONPATH=$PWD/code PYTHONUTF8=1 python3 \
        code/deeparche/scripts/manual_session_lock_check.py

macOS/Linux 本机亦可运行；本脚本不是 pytest/runner 套件。
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

CODE = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(CODE))

from deeparche.core.context import ContextManager  # noqa: E402
from deeparche.orch.event_journal import EventJournal  # noqa: E402
from deeparche.orch.session import FileSessionStore  # noqa: E402
from deeparche.orch.session_lock import (  # noqa: E402
    SessionBusy,
    SessionLease,
)

CHILD = """\
import os, sys
from deeparche.orch.session_lock import SessionLease
lease = SessionLease.acquire(sys.argv[1], sys.argv[2])
print("locked", flush=True)
cmd = sys.stdin.readline().strip()
if cmd == "release":
    lease.release()
elif cmd == "crash":
    os._exit(0)
print("done", flush=True)
"""


def _spawn(root: Path, sid: str) -> subprocess.Popen:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(CODE) + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.Popen(
        [sys.executable, "-c", CHILD, str(root), sid],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, encoding="utf-8",
        errors="replace", env=env)
    line = proc.stdout.readline() if proc.stdout is not None else ""
    if line.strip() != "locked":
        err = proc.stderr.read() if proc.stderr is not None else ""
        proc.kill()
        raise SystemExit(f"child 未能持锁：{line!r} {err}")
    return proc


def main() -> int:
    root = Path(tempfile.mkdtemp(prefix="dach_manual_lease_"))
    sid = "manual"
    proc = _spawn(root, sid)
    try:
        try:
            SessionLease.acquire(root, sid)
        except SessionBusy:
            print("✅ 第二进程 acquire：session busy")
        else:
            proc.kill()
            raise SystemExit("❌ 第二进程 acquire 未被拒绝")
        proc.stdin.write("release\n")
        proc.stdin.flush()
        assert proc.stdout.readline().strip() == "done"
        proc.wait(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()
    lease = SessionLease.acquire(root, sid)
    lease.release()
    print("✅ 正常 release 后可 acquire")

    # A 写入 → release → B acquire 后读到最新事件
    hold = SessionLease.acquire(root, sid)
    ctx = ContextManager("SYS")
    journal = EventJournal(root, sid, lease=hold)
    ctx.attach_event_journal(journal)
    ctx.ensure_epoch("SYS", [])
    ctx.add_user("POSIX 手动锁写入")
    ctx.flush_event_journal()
    journal.close()
    hold.release()
    store = FileSessionStore(root)
    store.acquire_writer(sid, "manual-lock-owner")
    try:
        loaded = store.load_window(sid)
        texts = [
            part.get("text")
            for ev in (loaded or {}).get("events") or []
            for part in ((ev.get("payload") or {}).get("turn") or {}).get("parts") or []
        ]
        if "POSIX 手动锁写入" not in texts:
            raise SystemExit(f"❌ B acquire 后未读到最新事件：{texts}")
        print("✅ B acquire 后读取最新 events")
    finally:
        store.release_writer(sid, "manual-lock-owner")

    proc = _spawn(root, sid)
    try:
        proc.stdin.write("crash\n")
        proc.stdin.flush()
        proc.wait(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()
    lease = SessionLease.acquire(root, sid)
    lease.release()
    print("✅ crash（os._exit）后 OS 自动释放，可再 acquire")
    print("\nWSL/POSIX 手动锁测试通过 ✅（不纳入日常/CI）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
