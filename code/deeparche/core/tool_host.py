"""P6.1 ToolHost：独立 worker process + 一行 JSON IPC。

设计边界：
- **v1 每次调用一个 worker process**（不持久、不自动重启；P6.2 再做）；
- 复用 `core.process` 的 containment（Windows Job Object / POSIX 进程组 /
  taskkill 兜底）与进程树 kill；不新建第二套 kill；
- stdin/stdout 是 **UTF-8 JSON Lines 字节流**（stdin 一行 JSON 参数；
  stdout 恰好一行 JSON 结果）；stderr 只作诊断；
- 非 UTF-8/非 JSON/多行 stdout ⇒ 结构化协议错误，绝不把污染输出当工具结果；
- 调用方（ToolRegistry）提供 CallGrant/CallLease；本模块只检查并注册
  process cleanup，不写 EventLog、不写第二份结果。
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
from dataclasses import dataclass
from typing import Any

from deeparche.core.errors import TOOL_CRASH, TOOL_TIMEOUT
from deeparche.core.process import _make_containment
from deeparche.core.tool_ipc import (
    ToolProtocolError,
    decode_message,
    encode_message,
)


@dataclass(frozen=True)
class ToolHostResult:
    text: str
    error_code: str | None = None
    outcome: str = "unknown"
    timed_out: bool = False
    exit_code: int | None = None
    stderr: str = ""


class _ProcessHandle:
    def __init__(self, proc: subprocess.Popen, containment: Any) -> None:
        self.proc = proc
        self.containment = containment
        self._lock = threading.RLock()
        self._closed = False
        self.kill_error: str | None = None

    def kill(self) -> None:
        with self._lock:
            if self._closed:
                return
            try:
                self.containment.kill()
            except Exception as exc:  # noqa: BLE001
                self.kill_error = str(exc)
                try:
                    self.proc.kill()
                except Exception:
                    pass

    def close(self) -> str | None:
        """杀进程树并关 containment；失败返回错误文本（不伪装 reaped）。"""
        with self._lock:
            if self._closed:
                return self.kill_error
            self._closed = True
            try:
                self.containment.kill()
            except Exception as exc:  # noqa: BLE001
                self.kill_error = str(exc)
            try:
                self.containment.close()
            except Exception as exc:  # noqa: BLE001
                if not self.kill_error:
                    self.kill_error = str(exc)
            return self.kill_error


class ToolHost:
    """scope-owned process tool host（有界并发；不持久化）。"""

    def __init__(self, *, cwd: str, env: dict[str, str] | None = None,
                 max_processes: int = 4,
                 python: str | None = None) -> None:
        self.cwd = str(cwd or os.getcwd())
        self.env = dict(env) if env is not None else None
        self.max_processes = max(1, int(max_processes))
        self.python = str(python or sys.executable)
        self._slots = threading.BoundedSemaphore(self.max_processes)
        self._handles: set[_ProcessHandle] = set()
        self._lock = threading.RLock()
        self._closed = False
        self._local = threading.local()

    @property
    def active(self) -> int:
        with self._lock:
            return len(self._handles)

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    def run(self, entry: str, args: dict[str, Any], *,
            grant: Any = None, lease: Any = None,
            timeout_s: float | None = None) -> ToolHostResult:
        if self._closed:
            return ToolHostResult("Error: ToolHost 已关闭", TOOL_CRASH,
                                  "unknown")
        if grant is not None and not getattr(grant, "active", False):
            return ToolHostResult("Error: 工具授权已失效", TOOL_CRASH,
                                  "unknown")
        if lease is not None and not getattr(lease, "active", False):
            return ToolHostResult("Error: 工具资源租约已关闭", TOOL_CRASH,
                                  "unknown")
        try:
            payload = encode_message(args)
        except Exception as exc:  # noqa: BLE001
            return ToolHostResult(
                f"Error: process 工具参数不可序列化（{exc}）",
                TOOL_CRASH, "unknown")
        self._slots.acquire()
        self._local.cleanup_error = None
        try:
            result = self._run_spawn(entry, payload, grant=grant, lease=lease,
                                     timeout_s=timeout_s)
            cleanup_error = getattr(self._local, "cleanup_error", None)
            if cleanup_error:
                return ToolHostResult(
                    "Error: process 清理失败，状态 unknown/quarantine"
                    f"（{cleanup_error}）", TOOL_CRASH, "unknown",
                    stderr=result.stderr)
            return result
        finally:
            self._slots.release()

    def _run_spawn(self, entry: str, payload: bytes, *,
                   grant: Any, lease: Any,
                   timeout_s: float | None) -> ToolHostResult:
        cmd = [self.python, "-m", "deeparche.core.tool_worker", str(entry)]
        env = dict(self.env) if self.env is not None else os.environ.copy()
        proc = None
        containment = None
        handle = None
        try:
            containment = _make_containment(suspend=False)
            kwargs = containment.spawn_kwargs()
            creationflags = kwargs.get("creationflags", 0)
            proc = subprocess.Popen(
                cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, cwd=self.cwd, env=env,
                text=False, close_fds=True, creationflags=creationflags,
                start_new_session=bool(kwargs.get("start_new_session", False)),
            )
            containment.after_spawn(proc)
            handle = _ProcessHandle(proc, containment)
            with self._lock:
                self._handles.add(handle)
            if lease is not None:
                lease.add_cleanup("process", handle.kill)
            if grant is not None:
                try:
                    grant.ensure_active()
                except Exception:
                    handle.kill()
                    return ToolHostResult(
                        "Error: 工具授权已失效", TOOL_CRASH, "unknown")
            effective_timeout = timeout_s
            if effective_timeout is None and lease is not None:
                deadline = getattr(lease, "deadline", None)
                if deadline is not None:
                    import time
                    effective_timeout = max(0.0, float(deadline) - time.time())
            try:
                out, err = proc.communicate(
                    input=payload, timeout=effective_timeout)
            except subprocess.TimeoutExpired:
                handle.kill()
                try:
                    out, err = proc.communicate(timeout=2.0)
                except Exception:  # noqa: BLE001
                    out, err = b"", b""
                if lease is not None and getattr(lease, "active", False):
                    lease.close("timeout", timed_out=True)
                return ToolHostResult(
                    "Error: process 工具超时", TOOL_TIMEOUT, "unknown",
                    timed_out=True, exit_code=proc.poll(),
                    stderr=_decode(err))
            stderr = _decode(err)
            if lease is not None and not getattr(lease, "active", False):
                return ToolHostResult(
                    "Error: 工具进程已取消（迟到结果丢弃）", TOOL_CRASH,
                    "unknown", exit_code=proc.poll(), stderr=stderr)
            if proc.returncode != 0:
                return ToolHostResult(
                    f"Error: process 工具退出码 {proc.returncode}",
                    TOOL_CRASH, "unknown", exit_code=proc.returncode,
                    stderr=stderr)
            return _parse_response(out, stderr=stderr,
                                   exit_code=proc.returncode)
        except Exception as exc:  # noqa: BLE001
            if handle is not None:
                handle.kill()
            return ToolHostResult(
                f"Error: process host 启动/执行失败（{exc}）",
                TOOL_CRASH, "unknown", stderr="")
        finally:
            if handle is not None:
                with self._lock:
                    self._handles.discard(handle)
                _err = handle.close()
                if _err:
                    self._local.cleanup_error = _err

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            handles = list(self._handles)
            self._handles.clear()
        for handle in handles:
            handle.kill()
            handle.close()


def _decode(raw: bytes) -> str:
    try:
        return raw.decode("utf-8", errors="replace")[:16384]
    except Exception:  # noqa: BLE001
        return ""


def _parse_response(out: bytes, *, stderr: str,
                    exit_code: int) -> ToolHostResult:
    try:
        payload = decode_message(out)
    except ToolProtocolError as exc:
        return ToolHostResult(
            f"Error: process stdout 协议错误（{exc}）", TOOL_CRASH,
            "unknown", exit_code=exit_code, stderr=stderr)
    if not isinstance(payload.get("text"), str):
        return ToolHostResult("Error: process 响应缺少 text 字符串",
                              TOOL_CRASH, "unknown",
                              exit_code=exit_code, stderr=stderr)
    outcome = str(payload.get("outcome") or
                  ("applied" if not payload.get("error_code") else "unknown"))
    if outcome not in ("applied", "not_applied", "unknown"):
        outcome = "unknown"
    code = payload.get("error_code")
    if code is not None and not isinstance(code, str):
        code = TOOL_CRASH
    return ToolHostResult(
        payload["text"], code, outcome, exit_code=exit_code, stderr=stderr)


__all__ = ["ToolHost", "ToolHostResult"]
