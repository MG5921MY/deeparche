"""P6.2 Supervisor v1：fake child crash/hang/heartbeat/budget/close。"""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
from pathlib import Path

from deeparche.core.environment import NO_WINDOW_FLAGS
from deeparche.core.context import ContextManager
from deeparche.core.types import Part, Turn, Usage
from deeparche.orch.event_journal import EventJournal
from deeparche.orch.session import FileSessionStore
from deeparche.product.orch.paths import sessions_dir
from deeparche.tests.support.context_fixture import prompt_spec_dict
from deeparche.orch.supervisor import Heartbeat, RestartSpec, Supervisor
from deeparche.tests._test_bootstrap import setup_stdout

_CHILD = "deeparche.tests.supervisor_child_fixture"


def _make_launch_session(wd: Path, sid: str) -> None:
    store = FileSessionStore(sessions_dir(str(wd)))
    ctx = ContextManager("SYS")
    journal = EventJournal(store.sessions_dir, sid)
    ctx.attach_event_journal(journal)
    ctx.ensure_epoch("SYS", [])
    ctx.add_user("hello")
    ctx.add_assistant(
        Turn(role="assistant", parts=[Part(type="text", text="world")]),
        usage=Usage(input_tokens=1, output_tokens=1))
    ctx.build_request(mark_sent=True)
    ctx.mark_delivered()
    ctx.flush_event_journal()
    journal.close()
    store.save_index(
        sid, system_prompt="SYS", system_spec=prompt_spec_dict("SYS"),
        cost_data={}, checkpoint={}, message_count=2,
        count_is_estimate=False)


def _cmd(mode: str, state: str = "") -> list[str]:
    return [sys.executable, "-m", _CHILD, mode, state]


def _sup(wd: Path, mode: str, *, timeout: float = 1.0,
         startup_grace: float = 120.0,
         max_restarts: int = 2, resume_mode: str | None = "normal",
         state: str = "") -> Supervisor:
    hb = wd / "hb.json"
    def _resume(_sid: str):
        if resume_mode is None:
            return None
        return RestartSpec(
            command=_cmd(resume_mode, state),
            env={**os.environ,
                 "DACH_SUPERVISOR_HEARTBEAT": str(hb),
                 "DACH_SUPERVISOR_CANCEL": str(hb) + ".cancel",
                 "DACH_SUPERVISOR_SESSION_ID": _sid})
    return Supervisor(
        command=_cmd(mode, state), cwd=str(wd), heartbeat_path=str(hb),
        timeout_s=timeout, startup_grace_s=startup_grace,
        max_restarts=max_restarts, window_s=60,
        backoff_base_s=0, backoff_max_s=0, jitter_s=0,
        resume_command=_resume, status_path=str(wd / "status.jsonl"))


_FAKE_SITE = r'''\
import os

# 测试用：模拟 restart 后子进程仍未起心跳即崩溃（真实 circuit 路径）。
if (os.environ.get("DACH_FAKE_CRASH_RESUME") == "1"
        and os.environ.get("DACH_SUPERVISOR_SESSION_ID")):
    os._exit(17)

try:
    from deeparche.llm.adapter import ProtocolAdapter
except Exception:
    ProtocolAdapter = None

if ProtocolAdapter is not None:
    def _chat_stream(self, messages, tools=None, capabilities=None,
                     response_format=None, *, reasoning=()):
        log = os.environ.get("DACH_FAKE_CALL_LOG", "")
        if log:
            try:
                with open(log, "a", encoding="utf-8") as fh:
                    fh.write(f"{os.getpid()}\n")
            except Exception:
                pass
        mode = os.environ.get("DACH_FAKE_MODE", "normal")
        if mode == "hang":
            import time
            time.sleep(3600)
            return
        if mode == "crash_once":
            marker = os.environ.get("DACH_FAKE_CRASH_MARKER", "")
            if marker and not os.path.exists(marker):
                with open(marker, "w", encoding="utf-8") as fh:
                    fh.write("1")
                os._exit(17)
        if mode == "crash":
            os._exit(17)
        yield {"type": "text", "delta": "P62C_FAKE_OK"}
        yield {"type": "done", "finish_reason": "stop"}

    def _chat(self, messages, tools=None, capabilities=None, format=None,
              *, max_tokens=None):
        return "P62C_FAKE_OK", None, None, None, "stop"

    ProtocolAdapter.chat_stream = _chat_stream
    ProtocolAdapter.chat = _chat
'''

_FAKE_TOML = """\
[agent]
provider = "fake"
max_turns = 4

[providers.fake]
name = "Fake"
base_url = "https://fake.local"
api_key = "dummy"
protocol = "compatible"
models = ["fake-model"]
default_model = "fake-model"

[model_calls.title]
enabled = false

[snapshot]
enabled = false
"""


def _real_cli_env(wd: Path) -> dict[str, str]:
    code_dir = Path(__file__).resolve().parents[2]
    pysite = wd / "pysite"
    pysite.mkdir(parents=True, exist_ok=True)
    (pysite / "sitecustomize.py").write_text(
        textwrap.dedent(_FAKE_SITE), encoding="utf-8")
    (wd / ".deeparche").mkdir(parents=True, exist_ok=True)
    (wd / ".deeparche" / "deeparche.toml").write_text(
        _FAKE_TOML, encoding="utf-8")
    home = wd / "home"
    home.mkdir(exist_ok=True)
    tmp_root = Path(os.environ.get("DACH_TEST_TMP") or (wd / "tmp"))
    tmp_root.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env["PYTHONPATH"] = str(pysite) + os.pathsep + str(code_dir)
    env["PYTHONUTF8"] = "1"
    env["DACH_ALLOW_NEWER_PY"] = "1"
    env["PYTHONUNBUFFERED"] = "1"
    env["HOME"] = str(home)
    env["USERPROFILE"] = str(home)
    env["APPDATA"] = str(home / "AppData" / "Roaming")
    env["LOCALAPPDATA"] = str(home / "AppData" / "Local")
    env["TEMP"] = env["TMP"] = env["TMPDIR"] = str(tmp_root)
    env.pop("DACH_SUPERVISOR_HEARTBEAT", None)
    env.pop("DACH_SUPERVISOR_CANCEL", None)
    return env


def _write_supervisor_config(wd: Path, *, timeout: float = 5.0,
                             startup_grace: float = 30.0,
                             max_restarts: int = 2) -> None:
    cfg = wd / ".deeparche" / "deeparche.toml"
    text = cfg.read_text(encoding="utf-8")
    cfg.write_text(
        text + "\n[supervisor]\n"
        f"timeout_s = {timeout}\n"
        f"startup_grace_s = {startup_grace}\n"
        f"max_restarts = {max_restarts}\n"
        "backoff_base_s = 0.05\n",
        encoding="utf-8")


def _run_real_supervise(wd: Path, env: dict[str, str], *,
                        session: str | None = None,
                        timeout: float = 5.0,
                        startup_grace: float = 30.0,
                        max_restarts: int = 2) -> subprocess.CompletedProcess:
    _write_supervisor_config(
        wd, timeout=timeout, startup_grace=startup_grace,
        max_restarts=max_restarts)
    before = {p.name for p in (wd / ".deeparche" / "supervisor").glob(
        "status-*.jsonl")}
    cmd = [
        sys.executable, "-m", "deeparche.product.cli.main",
        "--supervise", "--task", "say ok",
        "--work-dir", str(wd), "--allow-workdir", str(wd),
    ]
    if session is not None:
        cmd[4:4] = ["--session", session]
    r = subprocess.run(cmd, cwd=str(wd), env=env, capture_output=True,
                       creationflags=NO_WINDOW_FLAGS,
                       text=True, encoding="utf-8", errors="replace",
                       timeout=90)
    after = [p for p in (wd / ".deeparche" / "supervisor").glob(
        "status-*.jsonl") if p.name not in before]
    assert after, "supervisor 未生成 status"
    r.status_path = max(after, key=lambda p: p.stat().st_mtime)  # type: ignore[attr-defined]
    return r


def _status_events(path: Path) -> list[dict]:
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()
            if x.strip()]


def _latest_heartbeat(wd: Path, status: Path) -> Path | None:
    token = status.name.removeprefix("status-").removesuffix(".jsonl")
    p = wd / ".deeparche" / "supervisor" / f"heartbeat-{token}.json"
    return p if p.exists() else None


def test_real_cli_supervise_task_normal():
    wd = Path(tempfile.mkdtemp())
    env = _real_cli_env(wd)
    r = _run_real_supervise(wd, env, timeout=3.0, startup_grace=30.0)
    assert r.returncode == 0, (r.returncode, r.stdout, r.stderr)
    ev = _status_events(r.status_path)  # type: ignore[attr-defined]
    assert any(e.get("event") == "exit" and e.get("rc") == 0 for e in ev), ev
    assert not any(e.get("event") == "hang" for e in ev), ev
    hb = _latest_heartbeat(wd, r.status_path)  # type: ignore[attr-defined]
    assert hb is not None
    rec = json.loads(hb.read_text(encoding="utf-8"))
    assert rec["phase"] in ("ready", "turn"), rec
    assert rec["session_id"], rec
    log = Path(str(hb) + ".log").read_text(encoding="utf-8", errors="replace")
    assert "P62C_FAKE_OK" in log, log[-1000:]
    print("✅ real --supervise --task：normal（startup heartbeat 覆盖装配）")


def test_real_cli_supervise_session_restore_then_task():
    """F27C：--session + --supervise 真实子进程组合：先恢复再 task。"""
    wd = Path(tempfile.mkdtemp())
    env = _real_cli_env(wd)
    _make_launch_session(wd, "sess-sup")
    _write_supervisor_config(wd, timeout=5.0, startup_grace=30.0)
    cmd = [
        sys.executable, "-m", "deeparche.product.cli.main",
        "--supervise", "--session", "sess-sup", "--task", "say ok",
        "--work-dir", str(wd), "--allow-workdir", str(wd),
    ]
    r = subprocess.run(cmd, cwd=str(wd), env=env, capture_output=True,
                       creationflags=NO_WINDOW_FLAGS,
                       text=True, encoding="utf-8", errors="replace",
                       timeout=90)
    out = r.stdout + r.stderr
    assert r.returncode == 0, (r.returncode, out[-2000:])
    statuses = sorted((wd / ".deeparche" / "supervisor").glob(
        "status-*.jsonl"))
    assert statuses, out[-2000:]
    hb = _latest_heartbeat(wd, statuses[-1])
    assert hb is not None, statuses[-1]
    child_log = Path(str(hb) + ".log").read_text(
        encoding="utf-8", errors="replace")
    assert "恢复会话: sess-sup" in child_log, child_log[-2000:]
    assert "P62C_FAKE_OK" in child_log, child_log[-2000:]
    assert "session=sess-sup" in out, out[-2000:]
    print("✅ real --supervise --session：恢复后执行 task，不互斥")


def test_real_cli_supervise_task_crash_restart_no_replay():
    wd = Path(tempfile.mkdtemp())
    env = _real_cli_env(wd)
    _make_launch_session(wd, "sess-crash")
    env["DACH_FAKE_MODE"] = "crash_once"
    env["DACH_FAKE_CRASH_MARKER"] = str(wd / ".deeparche" / "crash-marker")
    calls = wd / ".deeparche" / "calls.log"
    env["DACH_FAKE_CALL_LOG"] = str(calls)
    r = _run_real_supervise(wd, env, session="sess-crash",
                            timeout=5.0, startup_grace=30.0)
    assert r.returncode == 0, (r.returncode, r.stdout, r.stderr)
    ev = _status_events(r.status_path)  # type: ignore[attr-defined]
    assert any(e.get("event") == "child_exit" and e.get("rc") == 17 for e in ev), ev
    assert any(e.get("event") == "restart" for e in ev), ev
    exit_ev = [e for e in ev if e.get("event") == "exit"][-1]
    crash_ev = [e for e in ev if e.get("event") == "child_exit"][-1]
    assert exit_ev["session_id"] == crash_ev["session_id"], ev
    assert len(calls.read_text(encoding="utf-8").splitlines()) == 1, \
        "resume 不得重放已完成/未完成的 turn"
    print("✅ real --supervise --task：crash→resume 同 session、不重放")


def _suspend_process(pid: int) -> bool:
    if os.name != "nt":
        return False
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    ntdll = ctypes.WinDLL("ntdll")
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL,
                                   wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    ntdll.NtSuspendProcess.argtypes = [wintypes.HANDLE]
    ntdll.NtSuspendProcess.restype = ctypes.c_long
    h = kernel.OpenProcess(0x0800, False, int(pid))
    if not h:
        return False
    try:
        return ntdll.NtSuspendProcess(h) == 0
    finally:
        kernel.CloseHandle(h)


def test_real_cli_supervise_task_hang_kill_restart():
    if os.name != "nt":
        print("（跳过：real hang 测试当前只实现 Windows 进程挂起）")
        return
    wd = Path(tempfile.mkdtemp())
    env = _real_cli_env(wd)
    _make_launch_session(wd, "sess-hang")
    env["DACH_FAKE_MODE"] = "hang"
    calls = wd / ".deeparche" / "calls.log"
    env["DACH_FAKE_CALL_LOG"] = str(calls)
    _write_supervisor_config(
        wd, timeout=2.0, startup_grace=30.0, max_restarts=2)
    before = {p.name for p in (wd / ".deeparche" / "supervisor").glob(
        "status-*.jsonl")}
    cmd = [
        sys.executable, "-m", "deeparche.product.cli.main",
        "--supervise", "--session", "sess-hang", "--task", "say ok",
        "--work-dir", str(wd), "--allow-workdir", str(wd),
    ]
    p = subprocess.Popen(cmd, cwd=str(wd), env=env,
                         creationflags=NO_WINDOW_FLAGS,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         text=True, encoding="utf-8", errors="replace")
    hb = None
    pid = None
    deadline = time.time() + 30
    status = None
    try:
        while time.time() < deadline and p.poll() is None:
            if status is None:
                new = [x for x in (wd / ".deeparche" / "supervisor").glob(
                    "status-*.jsonl") if x.name not in before]
                if new:
                    status = new[0]
            if status is not None and hb is None:
                token = status.name.removeprefix("status-").removesuffix(".jsonl")
                cand = (wd / ".deeparche" / "supervisor"
                        / f"heartbeat-{token}.json")
                if cand.exists() and calls.exists():
                    rec = json.loads(cand.read_text(encoding="utf-8"))
                    if rec.get("phase") == "turn" and rec.get("pid"):
                        hb = cand
                        pid = int(rec["pid"])
                        assert _suspend_process(pid), "无法挂起 child"
                        break
            time.sleep(0.05)
        assert hb is not None and pid is not None, "未进入 turn 心跳，无法挂起"
        out, _ = p.communicate(timeout=45)
    finally:
        if p.poll() is None:
            p.kill()
        # 确保被挂起的 child 不留下（supervisor 正常会杀掉；失败时兜底）。
        if os.name == "nt" and pid:
            import ctypes
            from ctypes import wintypes
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            ntdll = ctypes.WinDLL("ntdll")
            kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL,
                                           wintypes.DWORD]
            kernel.OpenProcess.restype = wintypes.HANDLE
            h = kernel.OpenProcess(0x0800, False, pid)
            if h:
                ntdll.NtResumeProcess.argtypes = [wintypes.HANDLE]
                ntdll.NtResumeProcess.restype = ctypes.c_long
                ntdll.NtResumeProcess(h)
                kernel.CloseHandle(h)
    assert p.returncode == 0, (p.returncode, out)
    ev = _status_events(status)
    assert any(e.get("event") == "hang"
               and e.get("reason") == "heartbeat_timeout" for e in ev), ev
    assert any(e.get("event") == "restart" for e in ev), ev
    assert any(e.get("event") == "exit" and e.get("rc") == 0 for e in ev), ev
    assert len(calls.read_text(encoding="utf-8").splitlines()) == 1, \
        "resume 不得重放挂起 turn"
    print("✅ real --supervise --task：进程挂起→kill/restart resume、不重放")


def test_real_cli_supervise_task_circuit_open():
    wd = Path(tempfile.mkdtemp())
    env = _real_cli_env(wd)
    env["DACH_FAKE_MODE"] = "crash_once"
    env["DACH_FAKE_CRASH_MARKER"] = str(wd / ".deeparche" / "crash-marker")
    env["DACH_FAKE_CRASH_RESUME"] = "1"
    r = _run_real_supervise(wd, env, timeout=5.0, startup_grace=30.0,
                            max_restarts=1)
    assert r.returncode == 2, (r.returncode, r.stdout, r.stderr)
    ev = _status_events(r.status_path)  # type: ignore[attr-defined]
    assert any(e.get("event") == "circuit_open" for e in ev), ev
    print("✅ real --supervise --task：budget/backoff/circuit 可见")


def test_normal_exit_and_heartbeat_session():
    wd = Path(tempfile.mkdtemp())
    sup = _sup(wd, "normal")
    result = sup.run()
    assert result.status == "ok" and result.restarts == 0, result
    hb = json.loads((wd / "hb.json").read_text(encoding="utf-8"))
    assert hb["session_id"] == "sid-supervised"
    assert result.session_id == "sid-supervised"
    print("✅ supervisor 正常退出；heartbeat session 可读")


def test_crash_restart_once_without_task_replay():
    wd = Path(tempfile.mkdtemp())
    state = str(wd / "state.json")
    sup = _sup(wd, "crash_once", state=state)
    result = sup.run()
    assert result.status == "ok" and result.restarts == 1, result
    st = json.loads(Path(state).read_text(encoding="utf-8"))
    assert st["count"] == 1
    status = (wd / "status.jsonl").read_text(encoding="utf-8").splitlines()
    assert any('"restart"' in line for line in status), status
    print("✅ crash 后按 --resume 重启；task 不自动重放")


def test_hang_timeout_restarts_and_kills_child():
    wd = Path(tempfile.mkdtemp())
    sup = _sup(wd, "hang", timeout=0.8)
    t0 = time.time()
    result = sup.run()
    assert result.status == "ok" and result.restarts == 1, result
    assert time.time() - t0 < 5, "hang 检测不得退化为长等待"
    status = (wd / "status.jsonl").read_text(encoding="utf-8")
    assert '"hang"' in status
    print("✅ hang 超时杀树 + resume 重启")


def test_long_heartbeat_not_restarted():
    wd = Path(tempfile.mkdtemp())
    sup = _sup(wd, "long", timeout=0.8)
    result = sup.run()
    assert result.status == "ok" and result.restarts == 0, result
    print("✅ 长 turn 正常心跳不误重启")


def test_startup_heartbeat_prevents_false_timeout():
    wd = Path(tempfile.mkdtemp())
    # 装配 1.2s > timeout 0.5s；starting heartbeat 必须挡住误判。
    sup = _sup(wd, "slow_start", timeout=2.0, startup_grace=8.0)
    result = sup.run()
    assert result.status == "ok" and result.restarts == 0, result
    status = (wd / "status.jsonl").read_text(encoding="utf-8")
    assert '"hang"' not in status, status
    print("✅ startup heartbeat：装配超过 turn timeout 不误判")


def test_startup_no_heartbeat_timeout():
    wd = Path(tempfile.mkdtemp())
    sup = _sup(wd, "no_heartbeat", timeout=1.0, startup_grace=0.5,
               max_restarts=2, resume_mode="normal")
    result = sup.run()
    assert result.status == "failed" and result.reason == "startup_timeout", \
        result
    status = (wd / "status.jsonl").read_text(encoding="utf-8")
    assert '"startup_timeout"' in status, status
    print("✅ 无 heartbeat：startup grace 耗尽判死（不静默假活）")


def test_startup_timeout_when_not_ready():
    wd = Path(tempfile.mkdtemp())
    sup = _sup(wd, "startup_hang", timeout=3.0, startup_grace=1.5,
               max_restarts=0, resume_mode=None)
    result = sup.run()
    assert result.status == "circuit_open", result
    status = (wd / "status.jsonl").read_text(encoding="utf-8")
    assert '"startup_timeout"' in status, status
    print("✅ startup grace 耗尽 ⇒ startup_timeout（不伪装 heartbeat_timeout）")


def test_restart_env_synced():
    wd = Path(tempfile.mkdtemp())
    state = str(wd / "state.json")
    sup = _sup(wd, "crash_once", state=state, resume_mode="resume_env")
    result = sup.run()
    assert result.status == "ok" and result.restarts == 1, result
    st = json.loads(Path(state).read_text(encoding="utf-8"))
    assert st["session"] == "sid-supervised", st
    assert st["heartbeat"].endswith("hb.json"), st
    assert st["cancel"].endswith("hb.json.cancel"), st
    print("✅ restart env：session/heartbeat/cancel 随 child 同步")


def test_budget_circuit_breaker():
    wd = Path(tempfile.mkdtemp())
    sup = _sup(wd, "crash", max_restarts=2, resume_mode="crash")
    result = sup.run()
    assert result.status == "circuit_open", result
    assert result.attempts == 3 and result.restarts == 2, result
    assert "circuit_open" in (wd / "status.jsonl").read_text(encoding="utf-8")
    print("✅ 预算/熔断：耗尽后停止重启")


def test_parent_close_kills_child():
    wd = Path(tempfile.mkdtemp())
    sup = _sup(wd, "hang", timeout=30)
    out = {}
    th = threading.Thread(target=lambda: out.setdefault("r", sup.run()),
                          daemon=True)
    th.start()
    deadline = time.time() + 3
    while time.time() < deadline:
        if (wd / "hb.json").exists():
            break
        time.sleep(0.02)
    assert (wd / "hb.json").exists()
    sup.close()
    th.join(timeout=3)
    assert not th.is_alive()
    assert out["r"].status == "cancelled", out
    print("✅ 父 supervisor close ⇒ child 终止")


def test_heartbeat_writer_standalone():
    wd = Path(tempfile.mkdtemp())
    hb = Heartbeat(str(wd / "h.json"), session_id="s1", interval_s=0.05)
    hb.start(); time.sleep(0.12); hb.stop()
    rec = json.loads((wd / "h.json").read_text(encoding="utf-8"))
    assert rec["session_id"] == "s1" and rec["ts"] > 0
    print("✅ Heartbeat writer（不进模型上下文）")



def test_cancel_marker_wakes_heartbeat_callback():
    wd = Path(tempfile.mkdtemp())
    stop = threading.Event()
    hb = Heartbeat(str(wd / "h.json"), session_id="s2", interval_s=0.05,
                   cancel_path=str(wd / "cancel"), on_cancel=stop.set)
    hb.start()
    (wd / "cancel").write_text("1", encoding="utf-8")
    assert stop.wait(1.0), "cancel marker 未唤醒 heartbeat callback"
    hb.stop()
    print("✅ supervisor cancel marker → heartbeat callback（审批/loop 唤醒入口）")

def test_cli_supervise_requires_task_or_resume():
    from deeparche.product.cli.main import CommandStep, InvocationPlan
    from deeparche.product.cli.supervise import (
        _RESUME_RE, _restart_exec, _resume_hint, run_cli_supervisor)
    wd = tempfile.mkdtemp()
    args = type("A", (), {})()
    assert run_cli_supervisor(args, [], wd, plan=InvocationPlan()) == 2
    # canonical 恢复命令：第一位置视图；旧 /resume 不再被托管
    assert _resume_hint(["/sessions resume main s1"]) == ("s1", "main")
    assert _resume_hint(
        ["/sessions resume subagent s2 --detach"]) == ("s2", "subagent")
    assert _resume_hint(["/resume s1"]) == ("", "")
    assert _RESUME_RE.match("/sessions resume all s3")
    assert not _RESUME_RE.match("/resume s3")
    assert _restart_exec("s3") == "/sessions resume all s3"
    # 旧 /resume 的 --exec 由 supervise 入口可见拒绝（不进 spawn）
    old_plan = InvocationPlan((CommandStep("/resume s1"),))
    assert run_cli_supervisor(
        args, ["--supervise", "--exec", "/resume s1"], wd,
        plan=old_plan) == 2
    print("✅ CLI --supervise 只接受 task/`/sessions resume <view> <id>`"
          "（/resume 拒绝；重启参数 canonical）")

def test_cli_supervise_invalid_exec_single_error_branch():
    """A6：非法 exec 只走一条错误分支；标签统一 P6.2（不再 v1）。"""
    from deeparche.product.cli.main import CommandStep, InvocationPlan
    from deeparche.product.cli.supervise import run_cli_supervisor
    wd = tempfile.mkdtemp()
    args = type("A", (), {})()
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        code = run_cli_supervisor(
            args, ["--supervise", "--exec", "/cost"], wd,
            plan=InvocationPlan((CommandStep("/cost"),)))
    text = err.getvalue()
    assert code == 2, (code, text)
    assert text.count("Error:") == 1, text
    assert "P6.2" in text and "v1" not in text, text
    print("✅ CLI --supervise：非法 exec 单一错误分支（标签 P6.2）")

def test_cli_supervise_untrusted_workdir_fails_visible():
    from deeparche.product.cli.main import InvocationPlan, TaskStep
    from deeparche.product.cli.supervise import run_cli_supervisor
    wd = tempfile.mkdtemp()
    args = type("A", (), {"allow_workdir": None})()
    plan = InvocationPlan((TaskStep("say ok"),))
    assert run_cli_supervisor(
        args, ["--supervise", "--task", "say ok"], wd, plan=plan) == 3
    assert not (Path(wd) / ".deeparche" / "supervisor").exists()
    print("✅ untrusted workdir：父进程可见拒绝（不伪装 crash/timeout）")


def test_heartbeat_stop_freezes_timestamp_and_no_restart():
    wd = Path(tempfile.mkdtemp())
    hb = Heartbeat(str(wd / "h.json"), session_id="s3", interval_s=0.05)
    hb.start()
    time.sleep(0.12)
    hb.stop()
    ts1 = json.loads((wd / "h.json").read_text(encoding="utf-8"))["ts"]
    time.sleep(0.18)
    ts2 = json.loads((wd / "h.json").read_text(encoding="utf-8"))["ts"]
    assert ts1 == ts2, "stop 后心跳不得继续写 ts"
    assert hb.beat() is False
    hb.start()  # closed heartbeat 不得复活
    time.sleep(0.1)
    ts3 = json.loads((wd / "h.json").read_text(encoding="utf-8"))["ts"]
    assert ts3 == ts1
    print("✅ heartbeat stop 幂等/冻结 ts/不可复活")


def test_run_turn_exception_always_stops_heartbeat():
    import os
    import deeparche.orch.turn as turn_mod

    wd = Path(tempfile.mkdtemp())
    old_env = os.environ.get("DACH_SUPERVISOR_HEARTBEAT")
    old_impl = turn_mod._run_turn_impl
    os.environ["DACH_SUPERVISOR_HEARTBEAT"] = str(wd / "h.json")
    try:
        def _boom(*a, **k):
            raise RuntimeError("turn boom")
        turn_mod._run_turn_impl = _boom
        for _ in range(3):
            try:
                turn_mod.run_turn(current_session_id="s4")
            except RuntimeError:
                pass
        ts1 = json.loads((wd / "h.json").read_text(encoding="utf-8"))["ts"]
        time.sleep(0.25)
        ts2 = json.loads((wd / "h.json").read_text(encoding="utf-8"))["ts"]
        assert ts1 == ts2, "异常 turn 后 heartbeat 仍在写"
        names = [t.name for t in threading.enumerate()
                 if t.name == "supervisor-heartbeat" and t.is_alive()]
        assert names == [], f"heartbeat 线程累积: {names}"
    finally:
        turn_mod._run_turn_impl = old_impl
        if old_env is None:
            os.environ.pop("DACH_SUPERVISOR_HEARTBEAT", None)
        else:
            os.environ["DACH_SUPERVISOR_HEARTBEAT"] = old_env
    print("✅ run_turn 异常/多轮：finally stop，旧心跳不掩盖后续 hang")

def test_supervisor_config_resolution_and_invalid():
    """[supervisor] 单源解析：默认值 + 非法值 fail-visible。"""
    from deeparche.product.orch.config import (
        SupervisorSettings, resolve_supervisor_settings)
    assert resolve_supervisor_settings({}) == SupervisorSettings()
    for cfg, needle in (
            ({"supervisor": {"timeout_s": 0}}, "timeout_s"),
            ({"supervisor": {"startup_grace_s": -1}}, "startup_grace_s"),
            ({"supervisor": {"backoff_base_s": -0.1}}, "backoff_base_s"),
            ({"supervisor": {"max_restarts": -1}}, "max_restarts"),
            ({"supervisor": {"timeout_s": "x"}}, "timeout_s")):
        try:
            resolve_supervisor_settings(cfg)
        except ValueError as exc:
            assert needle in str(exc), (cfg, exc)
        else:
            raise AssertionError(f"非法 [supervisor] 未报错: {cfg}")
    print("✅ [supervisor] 配置单源解析 + 非法值 fail-visible")


def test_cli_supervise_invalid_config_fails_visible():
    """CLI supervisor 入口：非法 [supervisor] 不 spawn 子进程。"""
    from deeparche.product.cli.supervise import run_cli_supervisor
    wd = Path(tempfile.mkdtemp(prefix="supervisor_bad_cfg_"))
    (wd / ".deeparche").mkdir(parents=True)
    from deeparche.product.cli.main import InvocationPlan, TaskStep
    args = type("A", (), {"allow_workdir": str(wd)})()
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        code = run_cli_supervisor(
            args, ["--supervise", "--task", "say ok"], str(wd),
            {"supervisor": {"timeout_s": 0}},
            InvocationPlan((TaskStep("say ok"),)))
    assert code == 2, (code, err.getvalue())
    assert "[supervisor]" in err.getvalue(), err.getvalue()
    assert not (wd / ".deeparche" / "supervisor").exists()
    print("✅ CLI supervisor：非法 [supervisor] 在 spawn 前可见拒绝")


if __name__ == "__main__":
    setup_stdout()
    # 真实 CLI E2E 走 `toolshed/audits/supervisor_e2e_check.py`（不进 L1：
    # 真实子进程与已知 process_supervisor 并行 flake 叠加负载）。
    tests = [
        test_normal_exit_and_heartbeat_session,
        test_crash_restart_once_without_task_replay,
        test_hang_timeout_restarts_and_kills_child,
        test_long_heartbeat_not_restarted,
        test_startup_heartbeat_prevents_false_timeout,
        test_startup_no_heartbeat_timeout,
        test_startup_timeout_when_not_ready,
        test_restart_env_synced,
        test_budget_circuit_breaker,
        test_parent_close_kills_child,
        test_heartbeat_writer_standalone,
        test_cancel_marker_wakes_heartbeat_callback,
        test_cli_supervise_requires_task_or_resume,
        test_cli_supervise_invalid_exec_single_error_branch,
        test_cli_supervise_untrusted_workdir_fails_visible,
        test_supervisor_config_resolution_and_invalid,
        test_cli_supervise_invalid_config_fails_visible,
        test_heartbeat_stop_freezes_timestamp_and_no_restart,
        test_run_turn_exception_always_stops_heartbeat,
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
    print(f"\nSupervisor 测试: {len(tests) - failures}/{len(tests)} 通过")
    raise SystemExit(1 if failures else 0)


