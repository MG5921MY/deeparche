"""P6.2 local Supervisor v1：单机 child 托管 + 心跳 + 预算重启。

边界：
- 父 Supervisor 启动一个 agent host 子进程（CLI/任务入口不另起执行路径）；
- 子进程用 `core.process` containment（Windows Job / POSIX 进程组）托管，
  父关闭/重启时杀子进程树；
- 心跳文件由子进程的 **startup + turn** 两阶段主动刷新；父读取
  pid/session_id/phase/ts：starting 用独立 startup grace，ready/turn 用 timeout；
- 崩溃/挂起后按预算重启 `--resume <session>`；不自动重放 task/工具；
- 预算/退避/熔断状态写 supervisor JSONL，不进模型上下文。
"""

from __future__ import annotations

import json
import os
import random
import subprocess
import threading
import time
import warnings
from dataclasses import dataclass

from deeparche.core.atomic import replace_with_retry
from pathlib import Path
from typing import Any, Callable


class Heartbeat:
    """子进程心跳写入器（daemon；原子 replace；phase=starting/ready/turn）。"""

    def __init__(self, path: str, session_id: str = "",
                 interval_s: float = 0.2, *,
                 phase: str = "turn",
                 cancel_path: str | None = None,
                 on_cancel: Callable[[], None] | None = None) -> None:
        self.path = str(path)
        self.session_id = str(session_id or "")
        self.interval_s = max(0.05, float(interval_s))
        self.phase = str(phase or "turn")
        self.cancel_path = str(cancel_path or "")
        self.on_cancel = on_cancel
        self._cancelled = False
        self._closed = False
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    @classmethod
    def from_env(cls, session_id: str = "", *,
                 phase: str = "turn",
                 on_cancel: Callable[[], None] | None = None
                 ) -> "Heartbeat | None":
        path = str(os.environ.get("DACH_SUPERVISOR_HEARTBEAT") or "")
        if not path:
            return None
        return cls(path, session_id=session_id, phase=phase,
                   cancel_path=str(os.environ.get("DACH_SUPERVISOR_CANCEL")
                                   or ""), on_cancel=on_cancel)

    def beat(self) -> bool:
        if self._closed:
            return False
        path = Path(self.path)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name("." + path.name + ".tmp")
        with self._lock:
            payload = {
                "pid": os.getpid(), "session_id": self.session_id,
                "phase": self.phase, "ts": time.time(),
            }
            tmp.write_text(json.dumps(payload, ensure_ascii=False),
                           encoding="utf-8")
            replace_with_retry(tmp, path)
        return True

    def set_session_id(self, session_id: str) -> None:
        """装配后补齐 session id（初始 task 启动前未知）。"""
        with self._lock:
            if not self._closed:
                self.session_id = str(session_id or "")

    def mark_ready(self) -> bool:
        """装配完成：把心跳阶段从 starting 切到 ready（不新建线程）。"""
        with self._lock:
            if self._closed:
                return False
            self.phase = "ready"
        return self.beat()

    def _loop(self) -> None:
        while not self._stop.wait(self.interval_s):
            try:
                self.beat()
                if (self.cancel_path and not self._cancelled
                        and Path(self.cancel_path).exists()):
                    self._cancelled = True
                    if self.on_cancel is not None:
                        try:
                            self.on_cancel()
                        except Exception:  # noqa: BLE001
                            pass
            except Exception:  # noqa: BLE001 —— 心跳失败不阻断业务
                pass

    def start(self) -> None:
        if self._closed or self._thread is not None:
            return
        self.beat()
        t = threading.Thread(target=self._loop, daemon=True,
                             name="supervisor-heartbeat")
        self._thread = t
        t.start()

    def stop(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._stop.set()
        t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(timeout=1.0)
            if t.is_alive():
                warnings.warn(
                    "[supervisor] heartbeat thread join 超时（仍在运行）",
                    RuntimeWarning, stacklevel=2)
        self._thread = None


@dataclass(frozen=True)
class SupervisorResult:
    status: str
    restarts: int
    reason: str
    exit_code: int | None = None
    session_id: str = ""
    attempts: int = 1


@dataclass(frozen=True)
class RestartSpec:
    """restart 的 command + 完整 env（env 必须显式随 child 切换）。"""

    command: list[str]
    env: dict[str, str]


class Supervisor:
    """本地单 child supervisor（不分布式；不自动重放任务）。"""

    def __init__(self, *, command: list[str], cwd: str,
                 heartbeat_path: str, timeout_s: float = 60.0,
                 startup_grace_s: float = 120.0,
                 max_restarts: int = 2, window_s: float = 300.0,
                 backoff_base_s: float = 0.5,
                 backoff_max_s: float = 8.0, jitter_s: float = 0.2,
                 resume_command: Callable[[str], RestartSpec | None] | None = None,
                 env: dict[str, str] | None = None,
                 status_path: str | None = None,
                 capture_output: bool = False,
                 cancel_grace_s: float = 0.2) -> None:
        self.command = list(command)
        self.cwd = str(cwd)
        self.heartbeat_path = str(heartbeat_path)
        self.timeout_s = max(0.1, float(timeout_s))
        self.startup_grace_s = max(0.1, float(startup_grace_s))
        self.max_restarts = max(0, int(max_restarts))
        self.window_s = max(1.0, float(window_s))
        self.backoff_base_s = max(0.0, float(backoff_base_s))
        self.backoff_max_s = max(0.0, float(backoff_max_s))
        self.jitter_s = max(0.0, float(jitter_s))
        self.resume_command = resume_command
        self.env = dict(env) if env is not None else os.environ.copy()
        self.env["DACH_SUPERVISOR_HEARTBEAT"] = self.heartbeat_path
        self.cancel_path = self.heartbeat_path + ".cancel"
        self.env["DACH_SUPERVISOR_CANCEL"] = self.cancel_path
        self.cancel_grace_s = max(0.0, float(cancel_grace_s))
        self.status_path = status_path
        self.capture_output = bool(capture_output)
        self._proc: subprocess.Popen | None = None
        self._containment: Any = None
        self._log_fh: Any = None
        self._closed = False
        self._restart_times: list[float] = []
        self._session_id = ""

    def _status(self, event: str, **kw: Any) -> None:
        if not self.status_path:
            return
        try:
            p = Path(self.status_path)
            p.parent.mkdir(parents=True, exist_ok=True)
            rec = {"event": event, "ts": time.time(), **kw}
            with p.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False,
                                    sort_keys=True) + "\n")
        except Exception:  # noqa: BLE001
            pass

    def _read_heartbeat(self) -> dict | None:
        try:
            p = Path(self.heartbeat_path)
            if not p.is_file():
                return None
            raw = json.loads(p.read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else None
        except Exception:  # noqa: BLE001
            return None

    def _spawn(self) -> subprocess.Popen:
        from deeparche.core.process import _make_containment
        Path(self.heartbeat_path).parent.mkdir(parents=True, exist_ok=True)
        try:
            Path(self.heartbeat_path).unlink()
        except FileNotFoundError:
            pass
        try:
            Path(self.cancel_path).unlink()
        except FileNotFoundError:
            pass
        containment = _make_containment(suspend=False)
        kwargs = containment.spawn_kwargs()
        if self.capture_output:
            self._log_fh = open(self.heartbeat_path + ".log", "ab")
            stdout = self._log_fh
            stderr = subprocess.STDOUT
        else:
            stdout = None
            stderr = None
        try:
            proc = subprocess.Popen(
                self.command, cwd=self.cwd, env=self.env,
                stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr,
                text=False, close_fds=True,
                creationflags=kwargs.get("creationflags", 0),
                start_new_session=bool(kwargs.get("start_new_session", False)))
            containment.after_spawn(proc)
        except Exception:
            try:
                containment.close()
            except Exception:  # noqa: BLE001
                pass
            if self._log_fh is not None:
                self._log_fh.close()
                self._log_fh = None
            raise
        self._proc = proc
        self._containment = containment
        self._status("spawn", pid=proc.pid, command=self.command)
        return proc

    def _kill(self) -> None:
        p = self._proc
        if p is not None and p.poll() is None:
            try:
                self._containment.kill()
            except Exception:  # noqa: BLE001
                try:
                    p.kill()
                except Exception:
                    pass
        try:
            if self._containment is not None:
                self._containment.close()
        except Exception:  # noqa: BLE001
            pass
        self._containment = None
        self._proc = None
        if self._log_fh is not None:
            try:
                self._log_fh.close()
            except Exception:  # noqa: BLE001
                pass
            self._log_fh = None

    def _request_cancel(self) -> None:
        try:
            Path(self.cancel_path).write_text("1", encoding="utf-8")
        except Exception:  # noqa: BLE001
            return
        if self.cancel_grace_s > 0:
            time.sleep(self.cancel_grace_s)

    def close(self) -> None:
        self._closed = True
        self._request_cancel()
        self._kill()

    def _backoff(self, n: int) -> float:
        raw = min(self.backoff_max_s,
                  self.backoff_base_s * (2 ** max(0, n - 1)))
        jitter = random.uniform(0, self.jitter_s) if self.jitter_s else 0.0
        return raw + jitter

    def _can_restart(self, now: float) -> bool:
        cutoff = now - self.window_s
        self._restart_times = [x for x in self._restart_times if x >= cutoff]
        return len(self._restart_times) < self.max_restarts

    def run(self) -> SupervisorResult:
        attempts = 0
        last_rc = None
        last_reason = ""
        while not self._closed:
            attempts += 1
            try:
                proc = self._spawn()
            except Exception as exc:  # noqa: BLE001
                last_reason = f"spawn_failed: {exc}"
                self._status("spawn_failed", error=str(exc))
                break
            started = time.monotonic()
            while not self._closed:
                rc = proc.poll()
                if rc is not None:
                    last_rc = rc
                    hb = self._read_heartbeat() or {}
                    self._session_id = str(
                        hb.get("session_id") or self._session_id)
                    if rc == 0:
                        sid = self._session_id
                        self._status("exit", rc=0, session_id=sid)
                        self._kill()
                        return SupervisorResult(
                            "ok", attempts - 1, "exit_0", 0, sid, attempts)
                    last_reason = f"exit_{rc}"
                    self._status("child_exit", rc=rc, reason="crash",
                                 session_id=self._session_id)
                    break
                hb = self._read_heartbeat()
                if hb is not None:
                    self._session_id = str(
                        hb.get("session_id") or self._session_id)
                now_mono = time.monotonic()
                phase = "missing" if hb is None else str(hb.get("phase") or "turn")
                if hb is None:
                    # 连启动心跳都没有：仍属 startup 阶段，用独立 grace；
                    # 进程真失败会先 exit，由 child_exit 可见收口。
                    age = now_mono - started
                    timed_out = age > self.startup_grace_s
                    reason = "startup_timeout"
                elif phase in ("ready", "turn"):
                    # 装配已完成：只有 turn 心跳超时才判 hang。
                    age = time.time() - float(hb.get("ts") or 0)
                    timed_out = age > self.timeout_s
                    reason = "heartbeat_timeout"
                else:
                    # 装配/import 中：独立 startup grace，不被正常装配时间误伤。
                    age = now_mono - started
                    timed_out = age > self.startup_grace_s
                    reason = "startup_timeout"
                if timed_out:
                    last_reason = reason
                    last_rc = proc.poll()
                    self._status("hang", age_s=age, phase=phase,
                                 reason=reason, session_id=self._session_id)
                    break
                time.sleep(min(0.1, self.timeout_s / 4))
            if proc.poll() is None:
                self._request_cancel()
            self._kill()
            if self._closed:
                break
            now = time.monotonic()
            if not self._can_restart(now):
                self._status("circuit_open", reason=last_reason,
                             restarts=len(self._restart_times))
                return SupervisorResult(
                    "circuit_open", len(self._restart_times), last_reason,
                    last_rc, self._session_id, attempts)
            if self.resume_command is None or not self._session_id:
                self._status("no_resume", reason=last_reason,
                             session_id=self._session_id)
                return SupervisorResult(
                    "failed", len(self._restart_times), last_reason,
                    last_rc, self._session_id, attempts)
            spec = self.resume_command(self._session_id)
            if spec is None or not spec.command:
                self._status("no_resume_command", reason=last_reason)
                return SupervisorResult(
                    "failed", len(self._restart_times), last_reason,
                    last_rc, self._session_id, attempts)
            delay = self._backoff(len(self._restart_times) + 1)
            self._restart_times.append(now)
            self._status("restart", after=last_reason,
                         session_id=self._session_id, delay_s=delay,
                         command=list(spec.command))
            if delay > 0:
                time.sleep(delay)
            self.command = list(spec.command)
            self.env = dict(spec.env)
            self.env["DACH_SUPERVISOR_HEARTBEAT"] = self.heartbeat_path
            self.env["DACH_SUPERVISOR_CANCEL"] = self.cancel_path
        return SupervisorResult("cancelled", 0, "closed", last_rc,
                                self._session_id, attempts)


__all__ = ["Heartbeat", "RestartSpec", "Supervisor", "SupervisorResult"]

