"""P6.1 ToolHost：run_mode/process_entry、JSON IPC、进程树/取消/校验。"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from deeparche.core.background import BackgroundRunner
from deeparche.core.call_grant import CallGrantRegistry
from deeparche.core.call_lease import CallLeaseRegistry
from deeparche.core.context import ContextManager
from deeparche.core.errors import TOOL_CRASH, TOOL_TIMEOUT, ToolError
from deeparche.core.loop import AgentLoop
from deeparche.core.tool_host import ToolHost
from deeparche.core.tools import ToolRegistry
from deeparche.core.types import StreamEvent
from deeparche.tests._test_bootstrap import setup_stdout

_FIX = "deeparche.tests.tool_host_fixture"



_DEAD_STATES = frozenset({"Z", "X", "x"})


def _linux_proc_state(pid: int) -> str | None:
    """Linux `/proc/<pid>/stat` state；"" = 不存在，None = 不可判定。

    zombie/dead（Z/X）已不可运行——测试视为 gone，避免 CI 容器里
    PID 1 不回收孤儿时把已死进程误报为残留。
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


def _pid_alive(pid: int) -> bool:
    if sys.platform == "win32":
        from deeparche.core.environment import NO_WINDOW_FLAGS
        r = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
            capture_output=True, creationflags=NO_WINDOW_FLAGS)
        out = (r.stdout or b"").decode("utf-8", errors="replace")
        return str(pid) in out and "python" in out.lower()
    state = _linux_proc_state(pid)
    if state == "" or state in _DEAD_STATES:
        return False
    if state is not None:
        return True
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _win_proc_start_time(pid: int) -> float | None:
    try:
        import ctypes
        import ctypes.wintypes as w
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
        k.OpenProcess.restype = w.HANDLE
        k.GetProcessTimes.argtypes = [
            w.HANDLE, ctypes.POINTER(w.FILETIME),
            ctypes.POINTER(w.FILETIME), ctypes.POINTER(w.FILETIME),
            ctypes.POINTER(w.FILETIME),
        ]
        k.GetProcessTimes.restype = w.BOOL
        k.CloseHandle.argtypes = [w.HANDLE]
        h = k.OpenProcess(0x1000, False, int(pid))
        if not h:
            return None
        try:
            a, b, c, d = (w.FILETIME() for _ in range(4))
            if not k.GetProcessTimes(h, ctypes.byref(a), ctypes.byref(b),
                                     ctypes.byref(c), ctypes.byref(d)):
                return None
            return (int(a.dwHighDateTime) << 32 | int(a.dwLowDateTime)) / 1e7
        finally:
            k.CloseHandle(h)
    except Exception:
        return None


def _proc_start_time(pid: int) -> float | None:
    if sys.platform == "win32":
        return _win_proc_start_time(pid)
    try:
        import psutil
        return float(psutil.Process(pid).create_time())
    except Exception:
        return None


def _same_process(pid: int, started_at: float | None) -> bool:
    if not _pid_alive(pid):
        return False
    cur = _proc_start_time(pid)
    if cur is None:
        return _pid_alive(pid)
    if started_at is not None:
        return abs(cur - started_at) < 0.02
    return True


def _registry(host: ToolHost) -> ToolRegistry:
    reg = ToolRegistry()
    reg.process_host = host
    return reg


def _make(entry: str, name: str = "p", **meta):
    reg = _registry(ToolHost(cwd=os.getcwd()))
    reg.add(name=name, description=name,
            parameters={"type": "object", "properties": {}},
            process_entry=entry, **meta)
    return reg


def test_process_success_and_error_and_protocol():
    reg = _make(f"{_FIX}:echo")
    assert reg.get("p").run_mode == "process"
    _r = reg.execute("p", {"value": "x"})
    assert isinstance(_r, dict) and _r["text"] == "echo:x"
    assert _r["outcome"] == "applied"

    reg.add(name="bad", description="bad",
            parameters={"type": "object", "properties": {}},
            process_entry=f"{_FIX}:fail")
    try:
        reg.execute("bad", {})
    except ToolError as exc:
        assert exc.code == TOOL_CRASH and "expected failure" in str(exc)
    else:
        raise AssertionError("process error 必须结构化失败")

    for entry in ("noisy", "direct_stdout"):
        reg.add(name=entry, description=entry,
                parameters={"type": "object", "properties": {}},
                process_entry=f"{_FIX}:{entry}")
        try:
            reg.execute(entry, {})
        except ToolError as exc:
            assert exc.code == TOOL_CRASH, exc.code
        else:
            raise AssertionError(f"{entry} stdout 污染必须结构化失败")
    print("✅ process 成功/错误/stdout 污染协议")



def test_tool_ipc_codec_utf8_strict():
    """ToolHost 协议 codec：UTF-8 JSON Lines 往返与严格拒绝。"""
    from deeparche.core.tool_ipc import (
        ToolProtocolError,
        decode_message,
        encode_message,
    )

    payload = {"text": "协议中文: 状态\n😀", "outcome": "applied"}
    raw = encode_message(payload)
    assert raw.endswith(b"\n")
    assert decode_message(raw) == payload

    def _bad(data: bytes, *fragments: str) -> None:
        try:
            decode_message(data)
        except ToolProtocolError as exc:
            msg = str(exc)
            assert "offset" in msg and "total" in msg, msg
            for fragment in fragments:
                assert fragment in msg, msg
            assert "payload" not in msg.lower(), msg
        else:
            raise AssertionError(f"协议输入必须拒绝: {data!r}")

    _bad(b'{"text":"\xffSECRET"}\n', "UTF-8")
    _bad(b"not-json\n", "JSON")
    _bad(b'["x"]\n', "object")
    _bad(b'{"a":1}\n{"b":2}\n', "一行")
    print("✅ ToolHost IPC codec（UTF-8/非法字节/非 JSON/非 object/多行）")


def test_process_ipc_utf8_under_gbk():
    """ToolHost stdin/stdout 固定 UTF-8 字节协议（GBK 环境中文往返）。"""
    host = ToolHost(
        cwd=os.getcwd(),
        env={**os.environ, "PYTHONIOENCODING": "gbk"},
    )
    try:
        res = host.run(f"{_FIX}:echo_cn", {"value": "状态"})
    finally:
        host.close()
    assert res.error_code is None, res
    assert res.text == "协议中文: 状态", res.text
    print("✅ process IPC GBK 环境中文 stdin/stdout 往返")


def test_process_without_host_fails_closed():
    reg = ToolRegistry()
    reg.add(name="p", description="p",
            parameters={"type": "object", "properties": {}},
            process_entry=f"{_FIX}:echo")
    try:
        reg.execute("p", {"value": "x"})
    except ToolError as exc:
        assert "ToolHost" in str(exc)
    else:
        raise AssertionError("无 ToolHost 不得静默降级 inline")
    print("✅ process 无 ToolHost ⇒ fail-closed")
def test_registration_validation():
    reg = _registry(ToolHost(cwd=os.getcwd()))
    try:
        reg.add(name="no_entry", description="x",
                parameters={"type": "object", "properties": {}},
                run_mode="process")
    except ValueError:
        pass
    else:
        raise AssertionError("process 无 entry 必须注册失败")
    for entry in ("not_a_module:fn", f"{_FIX}:absent"):
        try:
            reg.add(name="bad_entry", description="x",
                    parameters={"type": "object", "properties": {}},
                    process_entry=entry)
        except ValueError:
            pass
        else:
            raise AssertionError(f"非法 entry 必须失败: {entry}")
    try:
        reg.add(name="bad_mode", description="x",
                parameters={"type": "object", "properties": {}},
                fn=lambda: "x", run_mode="weird")
    except ValueError:
        pass
    else:
        raise AssertionError("非法 run_mode 必须失败")

    def closure(_args):
        return {"text": "x"}

    try:
        reg.add(name="closure", description="x",
                parameters={"type": "object", "properties": {}},
                fn=closure, process_entry=f"{_FIX}:echo")
    except ValueError:
        pass
    else:
        raise AssertionError("process 闭包 fn 必须失败")
    print("✅ 注册期：缺 entry/导入/闭包/非法 mode 全部失败")


def test_process_timeout_cancel_and_child_reap():
    grants = CallGrantRegistry()
    leases = CallLeaseRegistry()
    host = ToolHost(cwd=os.getcwd(), max_processes=1)

    g = grants.issue("hang", {})
    lease = leases.create(g)
    res = host.run(f"{_FIX}:hang", {}, grant=g, lease=lease, timeout_s=0.2)
    assert res.error_code == TOOL_TIMEOUT and res.timed_out, res
    assert lease.status == "timeout" and not g.active
    assert host.active == 0

    g2 = grants.issue("hang2", {})
    l2 = leases.create(g2)
    out = {}

    def _run():
        out["r"] = host.run(f"{_FIX}:hang", {}, grant=g2, lease=l2)

    th = threading.Thread(target=_run, daemon=True)
    th.start()
    time.sleep(0.3)
    l2.close("cancelled")
    th.join(timeout=3)
    assert not th.is_alive(), "取消后 process host 必须收敛"
    assert out["r"].error_code == TOOL_CRASH
    assert host.active == 0

    pidfile = Path(tempfile.mkdtemp()) / "child.pid"
    g3 = grants.issue("child", {})
    l3 = leases.create(g3)
    res3 = host.run(f"{_FIX}:spawn_child", {"pidfile": str(pidfile)},
                    grant=g3, lease=l3)
    assert res3.text == "child-spawned"
    child_pid = int(pidfile.read_text(encoding="utf-8"))
    _started = _proc_start_time(child_pid)
    _deadline = time.time() + 5
    while time.time() < _deadline and _same_process(child_pid, _started):
        time.sleep(0.05)
    assert not _same_process(child_pid, _started), (
        f"孙进程未被回收: {child_pid}; started={_started!r}; "
        f"now={_proc_start_time(child_pid)!r}")
    host.close()
    leases.close()
    grants.close()
    print("✅ timeout/取消/孙进程回收（Job/进程组）")



def test_background_process_lifecycle_and_grant_lease():
    reg = _make(f"{_FIX}:echo", name="bgp", background=True)
    ctx = ContextManager("SYS")
    runner = BackgroundRunner()

    class LLM:
        def __init__(self):
            self.turn = 0
            self.seen = False

        def stream(self, messages, tools=None, capabilities=None):
            self.turn += 1
            if self.turn == 1:
                yield StreamEvent(type="tool_call", tool_call={
                    "id": "bgp1", "name": "bgp",
                    "arguments": {"value": "bg"}})
                yield StreamEvent(type="done")
            else:
                self.seen = "echo:bg" in str(messages)
                yield StreamEvent(type="text", delta="done")
                yield StreamEvent(type="done", content="done")

    llm = LLM()
    loop = AgentLoop(llm=llm, context=ctx, tools=reg,
                     background_runner=runner, max_turns=3)
    evs = list(loop.run_stream("go"))
    assert llm.seen, "后台 process 结果必须注入"
    starts = [e for e in ctx.events if e.kind == "sys_tool_start"]
    ends = [e for e in ctx.events if e.kind == "sys_tool_end"]
    assert len(starts) == 1 and len(ends) == 1, (starts, ends)
    assert ends[0].payload["status"] == "completed"
    assert runner._tasks and all(
        t.grant is not None and t.lease is not None
        for t in runner._tasks.values())
    assert any(e.type == "tool_result" and "background_task" in (e.tool_result or "")
               for e in evs)
    print("✅ background+process：start/end、grant/lease、结果注入")


def test_scope_close_kills_process_host():
    from deeparche.orch.scope import SessionScope
    scope = SessionScope(session_id="p61")
    grants = CallGrantRegistry()
    leases = CallLeaseRegistry()
    host = ToolHost(cwd=os.getcwd(), max_processes=1)
    scope.own("call_grants", grants)
    scope.own("call_leases", leases)
    scope.own("tool_host", host, closer=lambda h: h.close())
    grant = grants.issue("scope", {})
    lease = leases.create(grant)
    out = {}

    def _run():
        out["r"] = host.run(f"{_FIX}:hang", {}, grant=grant, lease=lease)

    th = threading.Thread(target=_run, daemon=True)
    th.start(); time.sleep(0.2)
    scope.close()
    th.join(3)
    assert not th.is_alive(), "scope.close 未杀掉 process host"
    assert host.active == 0 and lease.closed and not grant.active
    print("✅ scope.close 杀掉 ToolHost 进程树并收 lease")
def test_process_slots_bounded():
    host = ToolHost(cwd=os.getcwd(), max_processes=1)
    grants = CallGrantRegistry()
    leases = CallLeaseRegistry()
    g1, g2 = grants.issue("h1", {}), grants.issue("h2", {})
    l1, l2 = leases.create(g1), leases.create(g2)
    outs = {}

    def _run(key, grant, lease):
        outs[key] = host.run(f"{_FIX}:hang", {}, grant=grant, lease=lease)

    t1 = threading.Thread(target=_run, args=("a", g1, l1), daemon=True)
    t2 = threading.Thread(target=_run, args=("b", g2, l2), daemon=True)
    t1.start(); time.sleep(0.15); t2.start(); time.sleep(0.2)
    assert host.active == 1, f"process slots 上限失效: {host.active}"
    l1.close("cancelled"); l2.close("cancelled")
    t1.join(3); t2.join(3)
    assert not t1.is_alive() and not t2.is_alive()
    assert host.active == 0
    host.close(); leases.close(); grants.close()
    print("✅ process slots 有界（max_processes=1 时 active≤1）")

def test_process_outcome_to_tool_end():
    def _run(entry, name):
        reg = _registry(ToolHost(cwd=os.getcwd()))
        reg.add(name=name, description=name,
                parameters={"type": "object", "properties": {}},
                process_entry=f"{_FIX}:{entry}")
        ctx = ContextManager("SYS")

        class LLM:
            def __init__(self):
                self.calls = 0

            def stream(self, messages, tools=None, capabilities=None):
                self.calls += 1
                if self.calls == 1:
                    yield StreamEvent(type="tool_call", tool_call={
                        "id": f"{name}-c", "name": name, "arguments": {}})
                    yield StreamEvent(type="done")
                else:
                    yield StreamEvent(type="text", delta="done")
                    yield StreamEvent(type="done", content="done")

        loop = AgentLoop(llm=LLM(), context=ctx, tools=reg, max_turns=1)
        evs = list(loop.run_stream("go"))
        ends = [e for e in ctx.events if e.kind == "sys_tool_end"]
        assert ends, (entry, evs)
        return ends[-1].payload

    assert _run("echo", "echo_applied")["outcome"] == "applied"
    assert _run("noop", "noop")["outcome"] == "not_applied"
    bad = _run("fail", "fail_tool")
    assert bad["status"] == "failed" and bad["outcome"] == "unknown", bad
    print("✅ process outcome → sys_tool_end.outcome（applied/not_applied/unknown）")
def test_process_tool_in_parallel_and_background_metadata():
    reg = _make(f"{_FIX}:echo", name="p1", background=True)
    reg.add(name="p2", description="p2",
            parameters={"type": "object", "properties": {}},
            process_entry=f"{_FIX}:echo")
    results = reg.execute_parallel([
        {"id": "a", "name": "p1", "arguments": {"value": "1"}},
        {"id": "b", "name": "p2", "arguments": {"value": "2"}},
    ], max_workers=2)
    assert [r[0] for r in results] == ["a", "b"]
    assert results[0][2]["text"] == "echo:1" and results[1][2]["text"] == "echo:2"
    assert results[0][2]["outcome"] == "applied"
    assert reg.get("p1").background is True
    assert reg.get("p1").run_mode == "process"
    print("✅ process + execute_parallel/background 元数据")


if __name__ == "__main__":
    setup_stdout()
    tests = [
        test_process_success_and_error_and_protocol,
        test_tool_ipc_codec_utf8_strict,
        test_process_ipc_utf8_under_gbk,
        test_process_without_host_fails_closed,
        test_registration_validation,
        test_process_timeout_cancel_and_child_reap,
        test_background_process_lifecycle_and_grant_lease,
        test_scope_close_kills_process_host,
        test_process_slots_bounded,
        test_process_tool_in_parallel_and_background_metadata,
        test_process_outcome_to_tool_end,
    ]
    failures = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            failures += 1
            print(f"❌ {fn.__name__}: {exc}")
            import traceback
            traceback.print_exc()
    print(f"\nToolHost 测试: {len(tests) - failures}/{len(tests)} 通过")
    raise SystemExit(1 if failures else 0)
