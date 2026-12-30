#!/usr/bin/env python3
"""RES-089：跨进程会话写租约（OS 锁 + owner 元数据 + acquire 后重载）。

覆盖：
- Windows/Linux/macOS 同一 session 第二 acquire ⇒ SessionBusy（不抢占）；
- 正常 release 后再 acquire；owner writer_epoch 递增；
- 锁文件残留但 OS 锁未持有 ⇒ acquire 成功；
- 子进程正常 release / crash（kill 类）后 OS 自动释放；
- A 写入并 release 后，B acquire 重新加载看到最新 events/checkpoint；
- 已释放/旧 epoch 租约的 writable EventJournal 被拒绝；
- read-only load / `--session` 启动预检不阻塞、不触发 repair；
- 锁产物为 `.locks/<safe-sid>/writer.lock` + `writer.json`；
- 旧扁平 `.locks/<sid>.lock/.owner` 不读取、不迁移、不参与判定；
- safe-sid 拒绝非法路径组件；超长 sid 使用稳定 sha256 目录；
- 锁文件不进入会话产物集合（copy/fork/sidecar 之外）。

Windows 实机为本任务主验证平台；macOS/Linux 若未在本机运行必须在报告中
标注未验证（WSL 手动锁测试见 `scripts/manual_session_lock_check.py`）。
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

code_dir = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402

from deeparche.core.context import ContextManager, ConversationEvent  # noqa: E402
from deeparche.core.environment import NO_WINDOW_FLAGS  # noqa: E402
from deeparche.orch.event_journal import EventJournal  # noqa: E402
from deeparche.orch.session import FileSessionStore  # noqa: E402
from deeparche.orch.session_lock import (  # noqa: E402
    SessionBusy,
    SessionLease,
    SessionLeaseLost,
    lease_is_held,
    lock_path,
    locks_dir,
    owner_path,
    read_owner,
)
from deeparche.product.orch.paths import sessions_dir  # noqa: E402
from deeparche.product.orch.session_store import (  # noqa: E402
    make_session_store,
    session_active,
)
from deeparche.tests.support.context_fixture import (  # noqa: E402
    prompt_spec_dict,
    write_event_session,
)

CHILD = '''\
import os
import sys
from deeparche.orch.session_lock import SessionLease
lease = SessionLease.acquire(sys.argv[1], sys.argv[2])
print("locked", flush=True)
cmd = sys.stdin.readline().strip()
if cmd == "release":
    lease.release()
elif cmd == "crash":
    os._exit(0)
print("done", flush=True)
'''


def _readline(proc: subprocess.Popen, timeout: float = 20.0) -> str:
    box: queue.Queue = queue.Queue()

    def _read() -> None:
        box.put(proc.stdout.readline() if proc.stdout is not None else "")

    threading.Thread(target=_read, daemon=True).start()
    try:
        return str(box.get(timeout=timeout))
    except queue.Empty:
        proc.kill()
        raise AssertionError("子进程未在超时内输出（锁测试挂起）")


def _spawn_holder(root: Path, sid: str) -> subprocess.Popen:
    env = dict(os.environ)
    env["PYTHONPATH"] = (str(code_dir) + os.pathsep
                         + env.get("PYTHONPATH", ""))
    env["PYTHONUTF8"] = "1"
    proc = subprocess.Popen(
        [sys.executable, "-c", CHILD, str(root), sid],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, encoding="utf-8",
        errors="replace", env=env, creationflags=NO_WINDOW_FLAGS)
    line = _readline(proc)
    if line.strip() != "locked":
        err = ""
        if proc.poll() is not None and proc.stderr is not None:
            err = proc.stderr.read()
        proc.kill()
        raise AssertionError(f"子进程未拿到锁：{line!r} {err}")
    return proc


def _send(proc: subprocess.Popen, command: str) -> None:
    assert proc.stdin is not None
    proc.stdin.write(command + "\n")
    proc.stdin.flush()


def _stop(proc: subprocess.Popen | None) -> None:
    if proc is None:
        return
    if proc.poll() is None:
        proc.kill()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        pass


def test_busy_release_epoch():
    root = Path(tempfile.mkdtemp(prefix="lease_busy_"))
    sid = "s1"
    lease = SessionLease.acquire(root, sid)
    assert lease.active and lease.writer_epoch == 0, lease.writer_epoch
    expected_dir = locks_dir(root) / sid
    assert lock_path(root, sid) == expected_dir / "writer.lock"
    assert owner_path(root, sid) == expected_dir / "writer.json"
    assert lock_path(root, sid).is_file()
    assert owner_path(root, sid).is_file()
    assert not (locks_dir(root) / f"{sid}.lock").exists()
    assert not (locks_dir(root) / f"{sid}.owner").exists()
    raw = json.loads(owner_path(root, sid).read_text(encoding="utf-8"))
    assert raw["session_id"] == sid
    assert raw["released"] is False
    owner = read_owner(root, sid)
    assert owner is not None and owner.pid == os.getpid()
    assert owner.writer_epoch == 0 and owner.released is False
    assert lease_is_held(root, sid) is True
    try:
        SessionLease.acquire(root, sid)
    except SessionBusy as exc:
        assert exc.owner is not None and exc.owner.pid == os.getpid(), exc
    else:
        raise AssertionError("第二 acquire 必须 SessionBusy")
    lease.release()
    assert lease.active is False
    owner = read_owner(root, sid)
    assert owner is not None and owner.released is True
    assert owner.writer_epoch == 1, owner.writer_epoch
    assert lease_is_held(root, sid) is False
    lease2 = SessionLease.acquire(root, sid)
    assert lease2.writer_epoch == 1, lease2.writer_epoch
    lease2.release()
    print("✅ 租约：第二 acquire busy；release 后可 acquire；epoch 递增")


def test_stale_flat_files_ignored():
    root = Path(tempfile.mkdtemp(prefix="lease_stale_"))
    sid = "stale"
    ldir = locks_dir(root)
    ldir.mkdir(parents=True)
    (ldir / f"{sid}.lock").write_bytes(b"x")
    (ldir / f"{sid}.owner").write_text(json.dumps({
        "session_id": sid, "pid": 999999, "host": "ghost",
        "started_at": 1.0, "writer_epoch": 7, "released": False,
    }), encoding="utf-8")
    assert lease_is_held(root, sid) is False      # 旧扁平 .lock 不参与判定
    lease = SessionLease.acquire(root, sid)       # 存在文件 ≠ 持有锁
    assert lease.active and lease.writer_epoch == 0, lease.writer_epoch
    owner = read_owner(root, sid)
    assert owner is not None and owner.pid == os.getpid()
    assert owner.writer_epoch == 0 and owner.session_id == sid
    assert owner_path(root, sid).is_file()
    stale = json.loads((ldir / f"{sid}.owner").read_text(encoding="utf-8"))
    assert stale["pid"] == 999999 and stale["writer_epoch"] == 7  # 旧文件未被改写
    lease.release()
    owner = read_owner(root, sid)
    assert owner is not None and owner.writer_epoch == 1
    stale = json.loads((ldir / f"{sid}.owner").read_text(encoding="utf-8"))
    assert stale["writer_epoch"] == 7, stale
    print("✅ 旧扁平 lock/owner 不读取、不迁移、不参与判定")


def test_writer_files_layout_and_raw_session_id():
    root = Path(tempfile.mkdtemp(prefix="lease_layout_"))
    sid = "0123456789ab"
    lease = SessionLease.acquire(root, sid)
    try:
        lock = lock_path(root, sid)
        owner_file = owner_path(root, sid)
        assert lock == locks_dir(root) / sid / "writer.lock", lock
        assert owner_file == locks_dir(root) / sid / "writer.json", owner_file
        assert lock.parent == owner_file.parent
        raw = json.loads(owner_file.read_text(encoding="utf-8"))
        assert raw["session_id"] == sid
        assert raw["released"] is False
    finally:
        lease.release()
    raw = json.loads(owner_path(root, sid).read_text(encoding="utf-8"))
    assert raw["released"] is True and raw["writer_epoch"] == 1, raw
    print("✅ 锁布局：.locks/<safe-sid>/writer.lock + writer.json（raw sid 保留）")


def test_safe_sid_component_and_long_hash():
    root = Path(tempfile.mkdtemp(prefix="lease_safe_"))
    for bad in ("", ".", "..", "a/b", "a\\b", "CON", "con.txt",
                "NUL", "com1", "LPT9", "trail.", "trail ", "a:b", "a?b"):
        try:
            lock_path(root, bad)
        except ValueError:
            continue
        raise AssertionError(f"非法 safe-sid 必须 ValueError：{bad!r}")

    long_sid = "x" * 300
    comp = lock_path(root, long_sid).parent.name
    assert len(comp) == 32 and all(c in "0123456789abcdef" for c in comp), comp
    assert lock_path(root, long_sid) == lock_path(root, long_sid)
    assert lock_path(root, "y" * 300).parent.name != comp

    lease = SessionLease.acquire(root, long_sid)
    try:
        owner = read_owner(root, long_sid)
        assert owner is not None and owner.session_id == long_sid
        assert owner_path(root, long_sid).parent.name == comp
        assert lease_is_held(root, long_sid) is True
    finally:
        lease.release()
    print("✅ safe-sid：非法组件拒绝；超长 sid 用 sha256 前 32 hex；raw sid 保留")


def test_cross_process_busy_release_and_crash():
    root = Path(tempfile.mkdtemp(prefix="lease_proc_"))
    sid = "proc1"
    proc = _spawn_holder(root, sid)
    try:
        assert lease_is_held(root, sid) is True
        try:
            SessionLease.acquire(root, sid)
        except SessionBusy as exc:
            assert exc.owner is not None and exc.owner.pid == proc.pid, exc.owner
        else:
            raise AssertionError("跨进程第二 acquire 必须 SessionBusy")
        _send(proc, "release")
        assert _readline(proc).strip() == "done"
        proc.wait(timeout=10)
    finally:
        _stop(proc)
    lease = SessionLease.acquire(root, sid)
    lease.release()

    proc = _spawn_holder(root, sid)
    try:
        _send(proc, "crash")                     # os._exit：不执行 release
        proc.wait(timeout=10)
    finally:
        _stop(proc)
    lease = SessionLease.acquire(root, sid)      # OS 已随进程终止释放
    assert lease.active
    owner = read_owner(root, sid)
    assert owner is not None and owner.pid == os.getpid()
    lease.release()
    print("✅ 跨进程：busy；正常 release 后可 acquire；crash 后 OS 自动释放")


def test_readonly_load_and_startup_preflight_do_not_block():
    work = Path(tempfile.mkdtemp(prefix="lease_ro_"))
    store = make_session_store(sessions_dir(work))
    sid = write_event_session(store, "ro1", "SYS", [
        {"role": "user", "content": "只读查看"},
        {"role": "assistant", "content": "可以"},
    ])
    proc = _spawn_holder(store.sessions_dir, sid)
    try:
        loaded = store.load_window(sid)
        assert loaded is not None and loaded.get("events"), loaded
        loaded["event_archive"].close()
        # --session 启动预检 = 只读 load_window（不 acquire、不 repair）。
        from deeparche.tests.support.session_lease_fixture import (
            startup_preflight,
        )
        rc, view, parent = startup_preflight(work, sid)
        assert rc == 0 and view == "main" and not parent, (rc, view, parent)
    finally:
        _stop(proc)
    print("✅ read-only load + --session 预检：持锁期间不阻塞、不写盘")


def test_lock_files_not_in_session_entries_or_copy():
    work = Path(tempfile.mkdtemp(prefix="lease_copy_"))
    root = work / "sessions"
    store = FileSessionStore(root)
    sid = write_event_session(store, "c1", "SYS", [
        {"role": "user", "content": "copy me"},
    ])
    holder = FileSessionStore(root)
    holder.acquire_writer(sid, "holder-owner")
    try:
        rels = [entry.rel for entry in store.session_entries(sid)]
        assert not any(".locks" in rel for rel in rels), rels
        target = FileSessionStore(work / "copy")
        result = store.copy_to(sid, target)
        assert result.get("ok"), result
        assert not (target.sessions_dir / ".locks").exists()
        copied = [entry.rel for entry in target.session_entries(sid)]
        assert not any(".locks" in rel for rel in copied), copied
    finally:
        holder.close()
    print("✅ 锁文件不进入 session_entries / copy（中央 .locks 目录）")


def test_old_epoch_rejected_and_reload_latest():
    root = Path(tempfile.mkdtemp(prefix="lease_epoch_"))
    sid = "guard"
    store = FileSessionStore(root)
    lease = store.acquire_writer(sid, "lease-owner-a")
    ctx = ContextManager("SYS")
    journal = EventJournal(root, sid, lease=lease)
    ctx.attach_event_journal(journal)
    ctx.ensure_epoch("SYS", [])
    ctx.add_user("A 写入")
    ctx.flush_event_journal()
    journal.close()
    epoch_before = lease.writer_epoch
    store.save_index(
        sid, system_prompt="SYS", checkpoint={"marker": "v2"},
        system_spec=prompt_spec_dict("SYS"), message_count=1,
        count_is_estimate=False)
    store.release_writer(sid, "lease-owner-a")
    assert lease.active is False

    try:
        EventJournal(root, sid, lease=lease)      # 旧 epoch writable 必须拒绝
    except SessionLeaseLost:
        pass
    else:
        raise AssertionError("已释放租约的 writable EventJournal 必须拒绝")

    lease2 = store.acquire_writer(sid, "lease-owner-b")
    assert lease2.writer_epoch > epoch_before, (
        epoch_before, lease2.writer_epoch)
    journal2 = EventJournal(root, sid, lease=lease2)
    seq = int(journal2.latest_seq() or 0) + 1
    journal2.append(ConversationEvent.from_dict({
        "event_id": f"evt-{seq:06d}", "seq": seq, "kind": "turn",
        "ts": "2026-12-02T00:00:00Z",
        "payload": {"turn": {"role": "user", "parts": [
            {"type": "text", "text": "B 写入"}]}},
    }), critical=True)
    loaded = store.load_window(sid)
    assert loaded is not None
    texts = [
        part.get("text")
        for ev in loaded.get("events") or []
        if ev.get("kind") == "turn"
        for part in ((ev.get("payload") or {}).get("turn") or {}).get("parts") or []
    ]
    assert "A 写入" in texts and "B 写入" in texts, texts
    assert (loaded.get("checkpoint") or {}).get("marker") == "v2", loaded.get("checkpoint")
    journal2.close()
    store.release_writer(sid, "lease-owner-b")
    print("✅ 旧 epoch 写入拒绝；B acquire 后读取最新 events/checkpoint")


def test_session_active_lease_first():
    work = Path(tempfile.mkdtemp(prefix="lease_active_"))
    root = work / ".deeparche" / "sessions"
    store = FileSessionStore(root)
    sid = write_event_session(store, "a1", "SYS", [
        {"role": "user", "content": "active"},
    ])
    assert session_active(str(work), sid) is False
    lease = store.acquire_writer(sid, "active-owner")
    try:
        assert session_active(str(work), sid) is True   # OS 租约优先
    finally:
        store.release_writer(sid, "active-owner")
    assert session_active(str(work), sid) is False
    hb_dir = work / ".deeparche" / "supervisor"
    hb_dir.mkdir(parents=True)
    (hb_dir / "heartbeat-1.json").write_text(json.dumps({
        "session_id": sid, "pid": os.getpid(), "ts": time.time(),
    }), encoding="utf-8")
    assert session_active(str(work), sid) is True       # 心跳仅诊断兜底
    print("✅ session_active：租约优先；supervisor 心跳仅诊断兜底")


def test_cmd_resume_busy_fail_visible():
    from deeparche.product.api.commands import CommandContext
    from deeparche.product.orch.actions import cmd_resume

    root = Path(tempfile.mkdtemp(prefix="lease_resume_"))
    store = FileSessionStore(root)
    sid = write_event_session(store, "busy1", "SYS", [
        {"role": "user", "content": "busy"},
    ])
    holder = FileSessionStore(root)
    holder.acquire_writer(sid, "holder-process-owner")
    emitted: list[str] = []
    ctx = CommandContext(
        session_mgr=store, current_session_id="",
        writer_owner="resume-root-owner",
        emit=lambda text, level="info": emitted.append(str(text)))
    try:
        result = cmd_resume(ctx, sid)
        assert not result.ok and result.code == "session_busy", result
        assert any("session busy" in text for text in emitted), emitted
    finally:
        holder.close()
    print("✅ /sessions resume：第二进程 busy ⇒ user_error（不进入对话）")


def main() -> int:
    setup_stdout()
    tests = [
        test_busy_release_epoch,
        test_stale_flat_files_ignored,
        test_writer_files_layout_and_raw_session_id,
        test_safe_sid_component_and_long_hash,
        test_cross_process_busy_release_and_crash,
        test_readonly_load_and_startup_preflight_do_not_block,
        test_lock_files_not_in_session_entries_or_copy,
        test_old_epoch_rejected_and_reload_latest,
        test_session_active_lease_first,
        test_cmd_resume_busy_fail_visible,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:                     # noqa: BLE001
            failed += 1
            import traceback
            print(f"❌ {fn.__name__}: {exc}")
            traceback.print_exc()
    if failed:
        print(f"\n会话租约测试: {len(tests) - failed}/{len(tests)} 通过")
        return 1
    print(f"\n会话租约测试全部通过 ✅（{len(tests)} 项）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
