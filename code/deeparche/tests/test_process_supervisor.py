# -*- coding: utf-8 -*-
"""进程生命周期精准测试（2026-10-21——shell 挂起根治）。

覆盖四个失败模式（参考 QwenPaw/Cline/Codex/DeepSeek）：
1. 父进程先退出、孙进程持有 stdout——完成权威必须是直接进程退出；
2. 超时是上界（timeout + grace），不是“开始杀”；
3. 取消/超时后子/孙进程无残留；
4. 编码只解码一次（不重跑），CRLF 规范化，stdin=DEVNULL。
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402
from deeparche.core.environment import NO_WINDOW_FLAGS  # noqa: E402
from deeparche.core.process import ProcessSupervisor  # noqa: E402


def _run(cmd: list[str], *, timeout: float | None = 5.0,
         disk_limit: int | None = None, capture_limit: int | None = None,
         on_spawn=None):
    kwargs = {}
    if disk_limit is not None:
        kwargs["disk_limit_bytes"] = disk_limit
    if capture_limit is not None:
        kwargs["capture_limit_bytes"] = capture_limit
    sup = ProcessSupervisor(**kwargs)
    return sup.run_foreground(cmd, timeout=timeout, on_spawn=on_spawn)


_STILL_ACTIVE = 259
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_ERROR_ACCESS_DENIED = 5
_DEAD_STATES = frozenset({"Z", "X", "x"})


def _linux_proc_state(pid: int) -> str | None:
    """Linux `/proc/<pid>/stat` state；"" = 不存在，None = 不可判定。

    zombie/dead（Z/X）已不可运行——测试必须视为 gone，否则 CI 容器里
    PID 1 不回收孤儿时会把已死进程误报为残留。
    """
    if not sys.platform.startswith("linux") or not os.path.isdir("/proc"):
        return None
    try:
        with open(f"/proc/{int(pid)}/stat", "rb") as fh:
            raw = fh.read().decode("utf-8", errors="replace")
    except FileNotFoundError:
        return ""
    except OSError:
        return None
    try:
        return raw.rsplit(")", 1)[1].split()[0]
    except IndexError:
        return None


def _win_proc_identity(pid: int) -> tuple[str, float | None, int]:
    """Windows 原生身份：返回 (status, 创建时间, 错误码)。

    status：
      - "ok"     进程存活且取得创建时间（可做 PID 复用比对）
      - "denied" 进程可能存活但无法查询（权限/竞态）——不得据此判同进程
      - "gone"   进程已退出/不存在
    """
    try:
        import ctypes
        import ctypes.wintypes as w
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
        k.OpenProcess.restype = w.HANDLE
        k.GetExitCodeProcess.argtypes = [w.HANDLE, ctypes.POINTER(w.DWORD)]
        k.GetExitCodeProcess.restype = w.BOOL
        k.GetProcessTimes.argtypes = [
            w.HANDLE, ctypes.POINTER(w.FILETIME),
            ctypes.POINTER(w.FILETIME), ctypes.POINTER(w.FILETIME),
            ctypes.POINTER(w.FILETIME),
        ]
        k.GetProcessTimes.restype = w.BOOL
        k.CloseHandle.argtypes = [w.HANDLE]
        h = k.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not h:
            err = ctypes.get_last_error()
            return ("denied" if err == _ERROR_ACCESS_DENIED else "gone",
                    None, err)
        try:
            code = w.DWORD()
            if not k.GetExitCodeProcess(h, ctypes.byref(code)):
                return "gone", None, ctypes.get_last_error()
            if code.value != _STILL_ACTIVE:
                return "gone", None, 0
            created = w.FILETIME()
            exited = w.FILETIME()
            kernel = w.FILETIME()
            user = w.FILETIME()
            if not k.GetProcessTimes(
                    h, ctypes.byref(created), ctypes.byref(exited),
                    ctypes.byref(kernel), ctypes.byref(user)):
                return "denied", None, ctypes.get_last_error()
            ticks = int(created.dwHighDateTime) << 32 | int(
                created.dwLowDateTime)
            return "ok", ticks / 10_000_000.0, 0
        finally:
            k.CloseHandle(h)
    except Exception:  # noqa: BLE001
        return "gone", None, -1


def _proc_identity(pid: int) -> tuple[str, float | None, int]:
    """跨平台进程身份（status 语义见 `_win_proc_identity`）。"""
    if pid <= 0:
        return "gone", None, 0
    if sys.platform == "win32":
        return _win_proc_identity(pid)
    state = _linux_proc_state(pid)
    if state == "" or state in _DEAD_STATES:
        return "gone", None, 0
    try:
        import psutil
        p = psutil.Process(pid)
        if p.status() in (getattr(psutil, "STATUS_ZOMBIE", "zombie"),
                          getattr(psutil, "STATUS_DEAD", "dead")):
            return "gone", None, 0
        return "ok", float(p.create_time()), 0
    except ImportError:
        try:
            os.kill(pid, 0)
            return "denied", None, 0
        except ProcessLookupError:
            return "gone", None, 0
        except PermissionError:
            return "denied", None, 0
    except Exception:  # noqa: BLE001
        return "gone", None, 0


def _proc_start_time(pid: int) -> float | None:
    """进程创建时间（仅 status=="ok" 时可用；用于 PID 复用比对）。"""
    status, current, _ = _proc_identity(pid)
    return current if status == "ok" else None


def _proc_details(pid: int) -> str:
    """失败取证：status/创建时间/错误码（区分 gone/denied/PID 复用）。"""
    status, current, err = _proc_identity(pid)
    return f"status={status} create={current!r} err={err}"


def _same_process(pid: int, started_at: float | None,
                  expected: float | None = None) -> bool:
    status, current, _err = _proc_identity(pid)
    if status == "gone":
        return False
    if status == "denied":
        # 无法取得身份：不得仅凭“PID 仍列出”判同进程——并行邻居 PID 复用
        # 会误报未清理，也会让 _kill_pid 误杀无关进程。
        return False
    if expected is not None:
        return abs(current - expected) < 0.02
    if started_at is not None:
        return abs(current - started_at) < 0.02
    return True


def _pid_alive(pid: int) -> bool:
    """进程存活（gone=false；denied=可能存活，但不可当同进程）。"""
    return _proc_identity(pid)[0] != "gone"


def _kill_pid(pid: int, started_at: float | None = None,
              expected: float | None = None) -> None:
    if pid <= 0:
        return
    # 只杀“仍是原进程”的 PID；否则 PID 复用会误杀并行邻居。
    if not _same_process(pid, started_at, expected):
        return
    if sys.platform == "win32":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=10,
            creationflags=NO_WINDOW_FLAGS,
        )
        return
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def test_quick_command():
    r = _run([sys.executable, "-c", "print('hello')"])
    assert r.exit_code == 0, r
    assert r.stdout.strip() == "hello", r
    assert not r.timed_out and not r.cancelled, r
    assert r.descendants_terminated == 0, r
    assert r.ownership in ("job", "process_group", "taskkill"), r
    print("✅ 快速命令（直接退出 + 无后代）")


def test_timeout_is_upper_bound():
    t0 = time.time()
    r = _run([sys.executable, "-c", "import time; time.sleep(30)"],
             timeout=1.0)
    elapsed = time.time() - t0
    assert r.timed_out, r
    assert elapsed < 5.0, f"超时不是上界：{elapsed:.1f}s"
    assert not r.residual_pids, r
    print(f"✅ 超时上界（{elapsed:.2f}s ≤ 5s；无残留）")


def test_orphan_descendant_does_not_hang():
    work = Path(tempfile.mkdtemp(prefix="proc_orphan_"))
    child = work / "child.py"
    child.write_text(
        "import ctypes, ctypes.wintypes as w, os, sys, time\n"
        "pid = os.getpid()\n"
        "created = time.time()\n"
        "try:\n"
        "    k = ctypes.WinDLL('kernel32', use_last_error=True)\n"
        "    k.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]\n"
        "    k.OpenProcess.restype = w.HANDLE\n"
        "    k.GetProcessTimes.argtypes = [w.HANDLE, ctypes.POINTER(w.FILETIME),\n"
        "        ctypes.POINTER(w.FILETIME), ctypes.POINTER(w.FILETIME),\n"
        "        ctypes.POINTER(w.FILETIME)]\n"
        "    k.GetProcessTimes.restype = w.BOOL\n"
        "    k.CloseHandle.argtypes = [w.HANDLE]\n"
        "    h = k.OpenProcess(0x1000, False, pid)\n"
        "    if h:\n"
        "        a, b, c, d = (w.FILETIME() for _ in range(4))\n"
        "        if k.GetProcessTimes(h, ctypes.byref(a), ctypes.byref(b),\n"
        "                             ctypes.byref(c), ctypes.byref(d)):\n"
        "            created = (int(a.dwHighDateTime) << 32\n"
        "                       | int(a.dwLowDateTime)) / 10000000.0\n"
        "        k.CloseHandle(h)\n"
        "except Exception:\n"
        "    pass\n"
        "open(sys.argv[1], 'w').write(f'{pid} {created:.6f}')\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    pidfile = work / "child.pid"
    parent = work / "parent.py"
    parent.write_text(
        "import os, subprocess, sys, time\n"
        "subprocess.Popen([sys.executable, sys.argv[1], sys.argv[2]])\n"
        "for _ in range(200):\n"
        "    if os.path.exists(sys.argv[2]):\n"
        "        break\n"
        "    time.sleep(0.02)\n"
        "print('parent-done', flush=True)\n",
        encoding="utf-8",
    )
    t0 = time.time()
    r = _run([sys.executable, str(parent), str(child), str(pidfile)],
             timeout=5.0)
    elapsed = time.time() - t0
    _parts = pidfile.read_text().split() if pidfile.exists() else []
    pid = int(_parts[0]) if _parts else 0
    _expected = (float(_parts[1]) if len(_parts) > 1
                 and sys.platform == "win32" else None)
    _started = _proc_start_time(pid)
    try:
        assert r.exit_code == 0, r
        assert "parent-done" in r.stdout, r
        assert elapsed < 3.0, f"孙进程持管道导致挂起：{elapsed:.1f}s"
        assert r.descendants_terminated >= 1, r
        # 进程树终止在 Windows 上是异步的：并行闸门下偶见“已发出终止、
        # 句柄尚未关闭”的瞬时存活。给 OS 一个有界收敛窗口（<=5s；并行
        # tasklist 本身也可能排队），超时仍活 ⇒ 真泄漏（断言不降级）。
        _deadline = time.time() + 5.0
        while (_same_process(pid, _started, _expected)
               and time.time() < _deadline):
            time.sleep(0.02)
        assert not _same_process(pid, _started, _expected), (
            f"孙进程未清理: pid={pid}; started={_started!r}; "
            f"expected={_expected!r}; now={_proc_details(pid)}; "
            f"result={r}")
        print(f"✅ 父先退出/孙持管道（{elapsed:.2f}s 收口；孙已清理）")
    finally:
        _kill_pid(pid, _started, _expected)


def test_cancel_kills_tree():
    work = Path(tempfile.mkdtemp(prefix="proc_cancel_"))
    pidfile = work / "pid"
    script = work / "sleep.py"
    script.write_text(
        "import os, sys, time\n"
        "open(sys.argv[1], 'w').write(str(os.getpid()))\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    box: dict = {}
    timer_box: dict = {}

    def on_spawn(handle):
        box["handle"] = handle
        timer = threading.Timer(0.5, handle.cancel)
        timer.daemon = True
        timer.start()
        timer_box["timer"] = timer

    t0 = time.time()
    r = _run([sys.executable, str(script), str(pidfile)],
             timeout=10.0, on_spawn=on_spawn)
    elapsed = time.time() - t0
    timer_box.get("timer").cancel()
    pid = int(pidfile.read_text().strip()) if pidfile.exists() else 0
    _started = _proc_start_time(pid)
    try:
        assert r.cancelled, r
        assert elapsed < 5.0, f"取消未及时返回：{elapsed:.1f}s"
        assert not _pid_alive(pid), f"取消后进程仍存活: pid={pid}"
        print(f"✅ 取消（{elapsed:.2f}s 返回；进程已清理）")
    finally:
        _kill_pid(pid, _started)


def test_stdin_devnull():
    t0 = time.time()
    r = _run([sys.executable, "-c",
              "import sys; sys.stdout.write(sys.stdin.read() or 'EOF')"],
             timeout=5.0)
    elapsed = time.time() - t0
    assert r.exit_code == 0, r
    assert "EOF" in r.stdout, r
    assert elapsed < 2.0, f"stdin 未隔离，可能抢父输入：{elapsed:.1f}s"
    print("✅ stdin=DEVNULL（不抢父进程输入）")


def test_gbk_decode_single_pass():
    if sys.platform != "win32":
        print("（跳过——GBK 回退仅 Windows 生效）")
        return
    work = Path(tempfile.mkdtemp(prefix="proc_gbk_"))
    counter = work / "count"
    script = work / "gbk.py"
    script.write_text(
        "import sys\n"
        "from pathlib import Path\n"
        "p = Path(sys.argv[1])\n"
        "p.write_text(str(int(p.read_text()) + 1) if p.exists() else '1')\n"
        "sys.stdout.buffer.write('中文'.encode('gbk'))\n",
        encoding="utf-8",
    )
    r = _run([sys.executable, str(script), str(counter)])
    assert r.exit_code == 0, r
    assert "中文" in r.stdout, r
    assert r.encoding_fallback, r
    assert counter.read_text() == "1", "编码回退不得重跑命令"
    print("✅ GBK 单次解码（命令只执行一次）")


def test_crlf_normalized():
    r = _run([sys.executable, "-c",
              "import sys; sys.stdout.buffer.write(b'a\\r\\nb')"])
    assert r.exit_code == 0, r
    assert r.stdout == "a\nb", repr(r.stdout)
    print("✅ CRLF → LF（孤立 CR 不受影响）")


def test_output_limit_kills_tree():
    script = (
        "import sys, time\n"
        "for _ in range(100):\n"
        "    sys.stdout.write('x' * 100 + '\\n')\n"
        "    sys.stdout.flush()\n"
        "    time.sleep(0.02)\n"
    )
    t0 = time.time()
    r = _run([sys.executable, "-c", script], timeout=10.0,
             disk_limit=300, capture_limit=300)
    elapsed = time.time() - t0
    assert r.output_exceeded, r
    assert elapsed < 5.0, f"磁盘上限未及时终止：{elapsed:.1f}s"
    print(f"✅ 输出磁盘上限（{elapsed:.2f}s 终止）")


def main() -> int:
    setup_stdout()
    tests = [
        test_quick_command,
        test_timeout_is_upper_bound,
        test_orphan_descendant_does_not_hang,
        test_cancel_kills_tree,
        test_stdin_devnull,
        test_gbk_decode_single_pass,
        test_crlf_normalized,
        test_output_limit_kills_tree,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    if failed:
        print(f"\n进程生命周期测试: {len(tests) - failed}/{len(tests)} 通过，"
              f"{failed} 失败")
        return 1
    print(f"\n进程生命周期测试全部通过 ✅（{len(tests)} 项）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
