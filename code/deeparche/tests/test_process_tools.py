# -*- coding: utf-8 -*-
"""常驻进程工具面精准测试（Phase 2——2026-10-21）。

覆盖：start/status/output/stop、启动即失败、日志上限、stop_all、
父进程退出后后代仍存活时的 stop 清理、cwd 越界拒绝。
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402
from deeparche.tests.support.subagent_fixture import with_assembler
from deeparche.core.environment import NO_WINDOW_FLAGS  # noqa: E402
from deeparche.core.process import (
    get_process_registry,
    stop_all_processes,
)
from deeparche.core.tools import ToolRegistry  # noqa: E402
from deeparche.builtin.process_tool import register_process_tools  # noqa: E402
from deeparche.core.errors import (  # noqa: E402
    PERMISSION_DENIED,
    SANDBOX_BLOCKED,
    TOOL_INVALID_ARGS,
    ToolError,
)


_DEAD_STATES = frozenset({"Z", "X", "x"})


def _linux_proc_state(pid: int) -> str | None:
    """Linux `/proc/<pid>/stat` state；"" = 不存在，None = 不可判定。"""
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
    if pid <= 0:
        return False
    if sys.platform == "win32":
        result = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
            creationflags=NO_WINDOW_FLAGS,
        )
        return str(pid) in (result.stdout or "")
    state = _linux_proc_state(pid)
    if state == "" or state in _DEAD_STATES:
        return False
    if state is not None:
        return True
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _kill_pid(pid: int, started_at: float | None = None) -> None:
    if pid <= 0:
        return
    # 只杀仍属于原进程的 PID，避免 PID 复用误杀并行邻居。
    if not _same_process(pid, started_at):
        return
    if sys.platform == "win32":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
            creationflags=NO_WINDOW_FLAGS,
        )
        return
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def _win_proc_start_time(pid: int) -> float | None:
    """Windows 原生创建时间（不依赖可选 psutil）。"""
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
            created = w.FILETIME()
            exited = w.FILETIME()
            kernel = w.FILETIME()
            user = w.FILETIME()
            if not k.GetProcessTimes(
                    h, ctypes.byref(created), ctypes.byref(exited),
                    ctypes.byref(kernel), ctypes.byref(user)):
                return None
            ticks = int(created.dwHighDateTime) << 32 | int(
                created.dwLowDateTime)
            return ticks / 10_000_000.0
        finally:
            k.CloseHandle(h)
    except Exception:  # noqa: BLE001
        return None


def _proc_start_time(pid: int) -> float | None:
    if sys.platform == "win32":
        return _win_proc_start_time(pid)
    try:
        import psutil
        return float(psutil.Process(pid).create_time())
    except Exception:  # noqa: BLE001
        return None


def _same_process(pid: int, started_at: float | None) -> bool:
    if not _pid_alive(pid):
        return False
    current = _proc_start_time(pid)
    if current is None:
        # 进程在两次查询之间退出：复检，避免把“正在退出”当成同进程。
        return _pid_alive(pid)
    if started_at is not None:
        return abs(current - started_at) < 0.02
    return True


def _text(out) -> str:
    return out if isinstance(out, str) else str(out.get("text", out))


def _make_registry(work: str, *, sandbox=None,
                   owner: str | None = None) -> tuple[ToolRegistry, str]:
    dump = os.path.join(work, ".deeparche", "tmp")
    reg = ToolRegistry()
    from deeparche.core.permission import Resource, Rule
    rules = (
        Rule("*", Resource("cmd", "rm*"), "deny"),
        Rule("*", Resource("cmd", "mkfs*"), "deny"),
    )
    register_process_tools(
        reg, work, dump_dir=dump, sandbox=sandbox, owner=owner,
        permission_rules=rules)
    return reg, dump


def _shell_cmd(*parts: str) -> str:
    """构造当前 shell 可执行的命令字符串（process_start 接受 shell 命令）。"""
    quoted = " ".join(f'"{p}"' for p in parts)
    return f"& {quoted}" if sys.platform == "win32" else quoted


def _script(work: str, name: str, body: str) -> str:
    path = Path(work) / name
    path.write_text(body, encoding="utf-8")
    return str(path)


def test_start_status_output_stop():
    work = tempfile.mkdtemp(prefix="proc_tool_")
    try:
        script = _script(
            work, "svc.py",
            "import sys, time\n"
            "print('hello-service', flush=True)\n"
            "time.sleep(30)\n",
        )
        reg, _ = _make_registry(work)
        out = reg.execute("process_start", {
            "command": _shell_cmd(sys.executable, script),
            "ready_timeout": 0.0,
        })
        text = _text(out)
        assert "status=running" in text, text
        proc_id = text.split("id=", 1)[1].split()[0]
        pid = int(text.split("pid=", 1)[1].split()[0])
        _started = _proc_start_time(pid)
        try:
            status = _text(reg.execute("process_status", {"id": proc_id}))
            assert "status=running" in status, status
            output = ""
            deadline = time.time() + 5
            while time.time() < deadline:
                output = _text(reg.execute("process_output",
                                           {"id": proc_id, "lines": 20}))
                if "hello-service" in output:
                    break
                time.sleep(0.1)
            assert "hello-service" in output, output
            stopped = _text(reg.execute("process_stop", {"id": proc_id}))
            assert "status=stopped" in stopped, stopped
            assert not _same_process(pid, _started), (
                f"stop 后仍存活: {pid}; started={_started!r}")
            print("✅ process start/status/output/stop")
        finally:
            _kill_pid(pid, _started)
    finally:
        stop_all_processes(work)


def test_cwd_target_is_authorization_base_and_start_cwd():
    """OUT-000335：先解析 target；相对 redirect 以 target 授权；start 用同一 target。"""
    from types import SimpleNamespace
    from unittest.mock import patch

    work = tempfile.mkdtemp(prefix="proc_cwd_base_")
    try:
        sub = Path(work) / "sub"
        sub.mkdir()
        captured_base: list[str] = []

        def fake_deny(action, command, shell, rules, *, base_dir=None):
            captured_base.append(base_dir)
            return SimpleNamespace(effect="deny", reason="target 相对设备")

        reg = ToolRegistry()
        register_process_tools(reg, work, permission_rules=())
        with patch("deeparche.builtin.process_tool.evaluate_command_surface",
                   side_effect=fake_deny):
            out = reg.execute("process_start", {
                "command": "echo hi > ../blocked.txt", "cwd": "sub"})
        assert isinstance(out, dict), out
        assert out.get("error_code") == "PERMISSION_DENIED", out
        assert captured_base == [str(sub.resolve())], captured_base

        captured_cwd: list[str] = []
        class FakeBg:
            def snapshot(self):
                return {"id": "p", "status": "running", "pid": 1,
                        "duration_s": 0,
                        "log_path": str(Path(work) / "p.log")}
        class FakeRegistry:
            def start(self, args, **kwargs):
                captured_cwd.append(kwargs["cwd"])
                return FakeBg()
        def fake_allow(action, command, shell, rules, *, base_dir=None):
            captured_base.append(base_dir)
            return SimpleNamespace(effect="allow", reason="")
        with patch("deeparche.builtin.process_tool.get_process_registry",
                   return_value=FakeRegistry()), \
             patch("deeparche.builtin.process_tool.evaluate_command_surface",
                   side_effect=fake_allow):
            ok = reg.execute("process_start", {"command": "echo hi",
                                               "cwd": "sub"})
            assert "process started" in _text(ok), ok
            assert captured_cwd[-1] == str(sub.resolve()), captured_cwd
            assert captured_base[-1] == str(sub.resolve()), captured_base
            captured_cwd.clear()
            ok = reg.execute("process_start", {"command": "echo hi"})
            assert "process started" in _text(ok), ok
            assert captured_cwd[-1] == str(Path(work).resolve()), captured_cwd
            assert captured_base[-1] == str(Path(work).resolve()), captured_base

        # 越界 target：授权/启动前拒绝，fake registry 不会被调用
        with patch("deeparche.builtin.process_tool.get_process_registry",
                   return_value=FakeRegistry()):
            bad = reg.execute("process_start", {
                "command": "echo hi", "cwd": ".."})
        assert isinstance(bad, dict), bad
        assert bad.get("error_code") == "TOOL_INVALID_ARGS", bad
        assert "cwd 无效" in bad.get("text", ""), bad
        print("✅ process_start：target 先解析/同 target 授权/同 target 执行/越界拒绝")
    finally:
        stop_all_processes(work)


def test_start_fails_immediately():
    work = tempfile.mkdtemp(prefix="proc_tool_fail_")
    try:
        reg, _ = _make_registry(work)
        out = reg.execute("process_start", {
            "command": _shell_cmd(sys.executable, "-c",
                                   "import sys; sys.exit(3)"),
            "ready_timeout": 5.0,
        })
        assert isinstance(out, dict), out
        assert out.get("error_code") == "TOOL_CRASH", out
        assert "exited during startup" in out.get("text", ""), out
        print("✅ 启动即失败（ready_timeout 捕获）")
    finally:
        stop_all_processes(work)


def test_log_limit_stops_process():
    work = tempfile.mkdtemp(prefix="proc_tool_log_")
    try:
        script = _script(
            work, "flood.py",
            "import sys, time\n"
            "for _ in range(200):\n"
            "    sys.stdout.write('x' * 100 + '\\n')\n"
            "    sys.stdout.flush()\n"
            "    time.sleep(0.02)\n",
        )
        log = os.path.join(work, "flood.log")
        reg = get_process_registry(work, os.path.join(work, ".deeparche", "tmp"))
        bg = reg.start([sys.executable, script], ready_timeout=0.0,
                       max_log_bytes=300)
        pid = bg.snapshot()["pid"]
        _started = _proc_start_time(pid)
        try:
            deadline = time.time() + 5
            status = ""
            while time.time() < deadline:
                status = bg.snapshot()["status"]
                if status != "running":
                    break
                time.sleep(0.1)
            assert status == "output_exceeded", status
            assert not _same_process(pid, _started), (
                f"日志上限后仍存活: {pid}; started={_started!r}")
            print("✅ 日志上限终止进程")
        finally:
            reg.stop(bg.id)
            _kill_pid(pid, _started)
    finally:
        stop_all_processes(work)


def test_stop_all():
    work = tempfile.mkdtemp(prefix="proc_tool_all_")
    try:
        reg, _ = _make_registry(work)
        pids = []
        for i in range(2):
            out = reg.execute("process_start", {
                "command": _shell_cmd(
                    sys.executable, "-c", "import time; time.sleep(30)"),
            })
            text = _text(out)
            pids.append(int(text.split("pid=", 1)[1].split()[0]))
        _starts = {p: _proc_start_time(p) for p in pids}
        stop_all_processes(work)
        deadline = time.time() + 15
        while (time.time() < deadline
               and any(_same_process(p, _starts[p]) for p in pids)):
            time.sleep(0.1)
        for pid in pids:
            assert not _same_process(pid, _starts[pid]), (
                f"stop_all 后仍存活: {pid}; started={_starts[pid]!r}; "
                f"now={_proc_start_time(pid)!r}; alive={_pid_alive(pid)}")
        print("✅ stop_all 清理全部常驻进程")
    finally:
        stop_all_processes(work)


def test_dangerous_command_rejected():
    """B2：process_start 与 shell 共用危险命令前置检查。"""
    work = tempfile.mkdtemp(prefix="proc_tool_danger_")
    try:
        reg, _ = _make_registry(work)
        out = reg.execute("process_start", {"command": "rm -rf /tmp/not-real"})
        assert isinstance(out, dict), out
        assert out.get("error_code") == PERMISSION_DENIED, out
        assert "拒绝执行危险命令" in out.get("text", ""), out
        assert _text(reg.execute("process_status", {})) == "no managed processes"
        print("✅ process_start 危险命令拒绝（与 shell 同源检查）")
    finally:
        stop_all_processes(work)


def test_sandbox_gate_rejects_docker_and_capability():
    """B2：Docker / capability_guard 不得被 process_start 绕过。"""
    work = tempfile.mkdtemp(prefix="proc_tool_sandbox_")
    try:
        class DockerSandbox:  # noqa: N801 - 用真实类名触发边界
            name = "docker"

        reg, _ = _make_registry(work, sandbox=DockerSandbox())
        out = reg.execute("process_start", {"command": "echo should-not-run"})
        assert isinstance(out, dict), out
        assert out.get("error_code") == SANDBOX_BLOCKED, out
        assert "docker" in out.get("text", "").lower(), out

        from deeparche.core.sandbox import CapabilitySandboxRunner
        cap = CapabilitySandboxRunner(max_capability_level="write")
        reg2, _ = _make_registry(work, sandbox=cap)
        out2 = reg2.execute("process_start", {"command": "echo should-not-run"})
        assert isinstance(out2, dict), out2
        assert out2.get("error_code") == SANDBOX_BLOCKED, out2
        assert "capability_guard" in out2.get("text", ""), out2
        print("✅ process_start 沙箱边界（docker / capability_guard 拒绝）")
    finally:
        stop_all_processes(work)


def test_owner_isolation_and_subagent_cleanup():
    """B2：owner 过滤 list/get/stop；子代理 close 只清自己的进程。"""
    work = tempfile.mkdtemp(prefix="proc_tool_owner_")
    pids: list[int] = []
    try:
        reg_a, _ = _make_registry(work, owner="runtime-a")
        reg_b, _ = _make_registry(work, owner="runtime-b")
        out_a = _text(reg_a.execute("process_start", {
            "command": _shell_cmd(sys.executable, "-c",
                                  "import time; time.sleep(30)")}))
        out_b = _text(reg_b.execute("process_start", {
            "command": _shell_cmd(sys.executable, "-c",
                                  "import time; time.sleep(30)")}))
        id_a = out_a.split("id=", 1)[1].split()[0]
        id_b = out_b.split("id=", 1)[1].split()[0]
        pids += [int(out_a.split("pid=", 1)[1].split()[0]),
                 int(out_b.split("pid=", 1)[1].split()[0])]
        _starts = {p: _proc_start_time(p) for p in pids}

        status_a = _text(reg_a.execute("process_status", {}))
        assert id_a in status_a and id_b not in status_a, status_a
        unknown = reg_a.execute("process_stop", {"id": id_b})
        assert isinstance(unknown, dict), unknown
        assert "unknown process id" in unknown.get("text", ""), unknown
        assert _same_process(pids[1], _starts[pids[1]]), \
            "A 不应误停 B 的进程"

        stop_all_processes(work, owner="runtime-a")
        deadline = time.time() + 5
        while (time.time() < deadline
               and _same_process(pids[0], _starts[pids[0]])):
            time.sleep(0.1)
        assert not _same_process(pids[0], _starts[pids[0]]), \
            "A 的进程应被 owner 停止"
        assert _same_process(pids[1], _starts[pids[1]]), \
            "B 的进程不应被 A 的 owner 停止"

        # 子代理 close：owner=sub-1 的进程只被自己清掉
        sub_reg, _ = _make_registry(work, owner="sub-1")
        out_sub = _text(sub_reg.execute("process_start", {
            "command": _shell_cmd(sys.executable, "-c",
                                  "import time; time.sleep(30)")}))
        pid_sub = int(out_sub.split("pid=", 1)[1].split()[0])
        _started_sub = _proc_start_time(pid_sub)
        pids.append(pid_sub)
        _starts[pid_sub] = _started_sub
        from deeparche.orch.subagent import (
            SubAgentDeps, SubAgentManager, SubAgentPolicy,
        )
        mgr = SubAgentManager(with_assembler(work_dir=work), SubAgentPolicy())
        mgr.close("sub-1")
        deadline = time.time() + 5
        while (time.time() < deadline
               and _same_process(pid_sub, _started_sub)):
            time.sleep(0.1)
        assert not _same_process(pid_sub, _started_sub), (
            f"子代理 close 应清理 owner=sub-1 的进程: pid={pid_sub}; "
            f"started={_started_sub!r}; now={_proc_start_time(pid_sub)!r}; "
            f"alive={_pid_alive(pid_sub)}")
        assert _same_process(pids[1], _starts[pids[1]]), \
            "子代理 close 不应误伤其他 owner"
        print("✅ owner 隔离 + 子代理 close 收口（不跨 runtime/子代理）")
    finally:
        for pid in pids:
            _kill_pid(pid, _starts.get(pid))
        stop_all_processes(work)


def test_cwd_escape_rejected():
    work = tempfile.mkdtemp(prefix="proc_tool_cwd_")
    try:
        reg, _ = _make_registry(work)
        out = reg.execute("process_start", {
            "command": _shell_cmd(sys.executable, "-c", "print(1)"),
            "cwd": "..",
        })
        assert isinstance(out, dict), out
        assert out.get("error_code") == "TOOL_INVALID_ARGS", out
        assert "工作区" in out.get("text", ""), out
        print("✅ cwd 越界拒绝（TOOL_INVALID_ARGS）")
    finally:
        stop_all_processes(work)


def test_missing_required_id_uses_invalid_args():
    """process_output/stop 漏参：统一 TOOL_INVALID_ARGS，无内部函数名/TypeError。"""
    work = tempfile.mkdtemp(prefix="proc_tool_req_")
    try:
        reg, _ = _make_registry(work)
        for name in ("process_output", "process_stop"):
            try:
                reg.execute(name, {})
                raise AssertionError(f"{name} 漏参应失败")
            except ToolError as exc:
                assert exc.code == TOOL_INVALID_ARGS, (name, exc.code)
                text = str(exc)
                assert "缺少必填参数" in text and "id" in text, text
                assert "register_process_tools" not in text, text
                assert "TypeError" not in text, text
        print("✅ process_output/process_stop 漏参：TOOL_INVALID_ARGS、无内部函数名")
    finally:
        stop_all_processes(work)


def test_product_registry_wiring():
    """产品注册面必须实际暴露 process_*（防接线漂移——头号缺陷类）。"""
    work = tempfile.mkdtemp(prefix="proc_tool_wire_")
    try:
        from deeparche.product.tools.registry import register_product_tools
        reg = ToolRegistry()
        register_product_tools(reg, work)
        names = set(reg.names)
        expected = {"process_start", "process_status",
                    "process_output", "process_stop"}
        assert expected <= names, f"产品工具面缺进程工具: {expected - names}"
        print("✅ 产品注册面接线（process_* 可达）")
    finally:
        stop_all_processes(work)


def test_unknown_id():
    work = tempfile.mkdtemp(prefix="proc_tool_unknown_")
    try:
        reg, _ = _make_registry(work)
        for tool in ("process_status", "process_output", "process_stop"):
            args = {"id": "not-exist"}
            out = reg.execute(tool, args)
            assert isinstance(out, dict), (tool, out)
            assert "unknown process" in out.get("text", ""), (tool, out)
        print("✅ 未知 id 可见错误")
    finally:
        stop_all_processes(work)


def test_stop_after_parent_exit_cleans_descendant():
    work = tempfile.mkdtemp(prefix="proc_tool_orphan_")
    try:
        child = _script(
            work, "child.py",
            "import os, sys, time\n"
            "open(sys.argv[1], 'w').write(str(os.getpid()))\n"
            "time.sleep(30)\n",
        )
        pidfile = os.path.join(work, "child.pid")
        parent = _script(
            work, "parent.py",
            "import subprocess, sys, time, os\n"
            "subprocess.Popen([sys.executable, sys.argv[1], sys.argv[2]])\n"
            "for _ in range(100):\n"
            "    if os.path.exists(sys.argv[2]): break\n"
            "    time.sleep(0.02)\n",
        )
        reg, _ = _make_registry(work)
        out = reg.execute("process_start", {
            "command": _shell_cmd(sys.executable, parent, child, pidfile),
            "ready_timeout": 1.0,
        })
        text = _text(out)
        proc_id = text.split("id=", 1)[1].split()[0]
        # 并行闸门下 child 可能尚未写完 pidfile（process_start 已返回）——
        # 有界等待，避免把调度抖动误判为“后代未创建”。
        _deadline = time.time() + 5
        while not os.path.exists(pidfile) and time.time() < _deadline:
            time.sleep(0.02)
        assert os.path.exists(pidfile), f"child pidfile 未生成: {pidfile}"
        child_pid = int(Path(pidfile).read_text().strip())
        _started_child = _proc_start_time(child_pid)
        try:
            status = ""
            deadline = time.time() + 5
            while time.time() < deadline:
                status = _text(reg.execute("process_status", {"id": proc_id}))
                if "status=exited" in status and "active=" in status:
                    break
                time.sleep(0.1)
            assert "status=exited" in status, status
            active = int(status.split("active=", 1)[1].split()[0])
            assert active >= 1, status
            reg.execute("process_stop", {"id": proc_id})
            _deadline = time.time() + 5
            while (time.time() < _deadline
                   and _same_process(child_pid, _started_child)):
                time.sleep(0.02)
            assert not _same_process(child_pid, _started_child), \
                f"后代未清理: {child_pid}; started={_started_child!r}"
            print("✅ 父退出后 stop 清理后代")
        finally:
            _kill_pid(child_pid, _started_child)
    finally:
        stop_all_processes(work)


def main() -> int:
    setup_stdout()
    tests = [
        test_start_status_output_stop,
        test_start_fails_immediately,
        test_log_limit_stops_process,
        test_stop_all,
        test_dangerous_command_rejected,
        test_sandbox_gate_rejects_docker_and_capability,
        test_owner_isolation_and_subagent_cleanup,
        test_cwd_escape_rejected,
        test_cwd_target_is_authorization_base_and_start_cwd,
        test_missing_required_id_uses_invalid_args,
        test_product_registry_wiring,
        test_unknown_id,
        test_stop_after_parent_exit_cleans_descendant,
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
        print(f"\n常驻进程工具测试: {len(tests) - failed}/{len(tests)} 通过，"
              f"{failed} 失败")
        return 1
    print(f"\n常驻进程工具测试全部通过 ✅（{len(tests)} 项）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
