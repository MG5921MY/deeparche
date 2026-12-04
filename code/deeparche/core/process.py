"""进程生命周期单源（2026-10-21——shell 挂起根治）。

设计（与 `QwenPaw` 临时文件路径、`DeepSeek` suspend→Job→resume、
`Codex` wait/containment 对齐）：

- **完成权威是直接子进程退出**，不是 stdout/stderr 管道 EOF；
- stdout/stderr 写临时文件（Windows `O_TEMPORARY`，POSIX `mkstemp`），
  后代继承写端不会阻塞 `wait()`；
- Windows 用 Job Object（`KILL_ON_JOB_CLOSE`）拥有进程树；
  POSIX 用 `start_new_session=True` + 记录 pgid + `killpg`；
- 超时/取消后**有界回收**：`poll()` / `waitpid(WNOHANG)`，绝不无限 `wait()`；
- 输出按字节解码一次（UTF-8 → GBK/locale → replace），**绝不重跑命令**；
- 统一 `\\r\\n → \\n`（孤立 `\\r` 保留），三端交付文本一致。

本模块只依赖标准库；平台差异集中在 `_Containment` 后端。
"""

from __future__ import annotations

import atexit
import ctypes
import locale
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import warnings
from dataclasses import dataclass
from functools import lru_cache
from types import SimpleNamespace
from typing import Any, Callable, Protocol

from deeparche.core.environment import NO_WINDOW_FLAGS

#: 单个 spool 文件的硬上限（运行中轮询；超限杀树）。
#: QwenPaw 同款默认 10MB——挡住 `yes`/死循环输出写满磁盘。
DEFAULT_DISK_LIMIT_BYTES = 10 * 1024 * 1024

#: 等待轮询间隔（磁盘上限/取消检查）。
DEFAULT_POLL_S = 0.2

#: 强杀后第一段有界等待。
KILL_GRACE_S = 0.5

#: 强杀后第二段有界等待（仍不退出则报告 residual）。
KILL_WAIT_S = 5.0


@dataclass(frozen=True)
class ProcessResult:
    """前台命令的结构化结果（跨平台同一契约）。"""

    exit_code: int | None
    stdout: str
    stderr: str
    timed_out: bool = False
    cancelled: bool = False
    output_exceeded: bool = False
    descendants_terminated: int = 0
    residual_pids: tuple[int, ...] = ()
    ownership: str = "none"
    encoding_fallback: bool = False
    duration_s: float = 0.0

    @property
    def output(self) -> str:
        """stdout + stderr（保持既有拼接顺序）。"""
        return self.stdout + self.stderr


class _RetrySpawn(Exception):
    """Windows suspend 路径在“进程尚未执行”时失败——可安全重试。"""


class _Containment(Protocol):
    ownership: str

    def spawn_kwargs(self) -> dict[str, Any]: ...

    def after_spawn(self, proc: subprocess.Popen[Any]) -> None: ...

    def terminate(self) -> None: ...

    def kill(self) -> None: ...

    def active_count(self) -> int: ...

    def descendant_count(self, direct_pid: int) -> int: ...

    def close(self) -> None: ...


@lru_cache(maxsize=1)
def _win_job_api() -> SimpleNamespace:
    """Windows Job Object / NtResumeProcess 的 ctypes 绑定（仅 Windows 调用）。"""
    import ctypes.wintypes as w

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    ntdll = ctypes.WinDLL("ntdll")

    class LARGE_INTEGER(ctypes.Structure):
        _fields_ = [("QuadPart", ctypes.c_longlong)]

    class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", LARGE_INTEGER),
            ("PerJobUserTimeLimit", LARGE_INTEGER),
            ("LimitFlags", w.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", w.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", w.DWORD),
            ("SchedulingClass", w.DWORD),
        ]

    class IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_ulonglong),
            ("WriteOperationCount", ctypes.c_ulonglong),
            ("OtherOperationCount", ctypes.c_ulonglong),
            ("ReadTransferCount", ctypes.c_ulonglong),
            ("WriteTransferCount", ctypes.c_ulonglong),
            ("OtherTransferCount", ctypes.c_ulonglong),
        ]

    class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    class JOBOBJECT_BASIC_ACCOUNTING_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("TotalUserTime", LARGE_INTEGER),
            ("TotalKernelTime", LARGE_INTEGER),
            ("ThisPeriodTotalUserTime", LARGE_INTEGER),
            ("ThisPeriodTotalKernelTime", LARGE_INTEGER),
            ("TotalPageFaultCount", w.DWORD),
            ("TotalProcesses", w.DWORD),
            ("ActiveProcesses", w.DWORD),
            ("TotalTerminatedProcesses", w.DWORD),
        ]

    class JOBOBJECT_BASIC_PROCESS_ID_LIST(ctypes.Structure):
        _fields_ = [
            ("NumberOfAssignedProcesses", w.DWORD),
            ("NumberOfProcessIdsInList", w.DWORD),
            ("ProcessIdList", ctypes.c_size_t * 64),
        ]

    kernel32.CreateJobObjectW.restype = w.HANDLE
    kernel32.OpenProcess.restype = w.HANDLE
    kernel32.CloseHandle.argtypes = [w.HANDLE]
    kernel32.CloseHandle.restype = w.BOOL
    kernel32.SetInformationJobObject.argtypes = [
        w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD,
    ]
    kernel32.SetInformationJobObject.restype = w.BOOL
    kernel32.AssignProcessToJobObject.argtypes = [w.HANDLE, w.HANDLE]
    kernel32.AssignProcessToJobObject.restype = w.BOOL
    kernel32.TerminateJobObject.argtypes = [w.HANDLE, w.UINT]
    kernel32.TerminateJobObject.restype = w.BOOL
    kernel32.QueryInformationJobObject.argtypes = [
        w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD, ctypes.c_void_p,
    ]
    kernel32.QueryInformationJobObject.restype = w.BOOL
    ntdll.NtResumeProcess.argtypes = [w.HANDLE]
    ntdll.NtResumeProcess.restype = ctypes.c_long
    kernel32.GetExitCodeProcess.argtypes = [
        w.HANDLE, ctypes.POINTER(w.DWORD),
    ]
    kernel32.GetExitCodeProcess.restype = w.BOOL
    kernel32.IsProcessInJob.argtypes = [
        w.HANDLE, w.HANDLE, ctypes.POINTER(w.BOOL),
    ]
    kernel32.IsProcessInJob.restype = w.BOOL
    kernel32.QueryFullProcessImageNameW.argtypes = [
        w.HANDLE, w.DWORD, w.LPWSTR, ctypes.POINTER(w.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = w.BOOL

    return SimpleNamespace(
        kernel32=kernel32,
        ntdll=ntdll,
        JOBOBJECT_EXTENDED_LIMIT_INFORMATION=JOBOBJECT_EXTENDED_LIMIT_INFORMATION,
        JOBOBJECT_BASIC_ACCOUNTING_INFORMATION=(
            JOBOBJECT_BASIC_ACCOUNTING_INFORMATION
        ),
        JOBOBJECT_BASIC_PROCESS_ID_LIST=JOBOBJECT_BASIC_PROCESS_ID_LIST,
        JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE=0x00002000,
        JobObjectExtendedLimitInformation=9,
        JobObjectBasicAccountingInformation=1,
        JobObjectBasicProcessIdList=3,
        PROCESS_SET_QUOTA=0x0100,
        PROCESS_TERMINATE=0x0001,
        PROCESS_SUSPEND_RESUME=0x0800,
        PROCESS_QUERY_LIMITED_INFORMATION=0x1000,
        STILL_ACTIVE=259,
    )


def _taskkill(pid: int, proc: subprocess.Popen[Any] | None = None) -> None:
    """Windows taskkill 兜底（`/F /T` 强制树杀；`CREATE_NO_WINDOW` 静默）。"""
    try:
        result = subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            creationflags=NO_WINDOW_FLAGS,
        )
        if (result.returncode != 0 and proc is not None
                and proc.poll() is None):
            detail = (result.stderr or "").strip()[:160]
            warnings.warn(
                f"[进程] taskkill 未成功（pid={pid}）: {detail or 'rc!=0'}",
                RuntimeWarning,
            )
    except Exception as exc:  # noqa: BLE001 - 兜底失败必须可见
        warnings.warn(f"[进程] taskkill 失败（pid={pid}）: {exc}", RuntimeWarning)


class _TaskkillContainment:
    """无 Job Object 时的 Windows 兜底（或显式降级）。"""

    ownership = "taskkill"

    def __init__(self) -> None:
        self._proc: subprocess.Popen[Any] | None = None
        self._pid: int | None = None

    def spawn_kwargs(self) -> dict[str, Any]:
        return {
            "creationflags": (
                NO_WINDOW_FLAGS
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            ),
        }

    def after_spawn(self, proc: subprocess.Popen[Any]) -> None:
        self._proc = proc
        self._pid = proc.pid

    def terminate(self) -> None:
        if self._pid is not None:
            _taskkill(self._pid, self._proc)

    def kill(self) -> None:
        self.terminate()

    def active_count(self) -> int:
        if self._proc is None:
            return 0
        return 0 if self._proc.poll() is not None else 1

    def descendant_count(self, direct_pid: int) -> int:
        if self._proc is None or self._proc.poll() is not None:
            return 0
        return 0 if self._pid == direct_pid else 1

    def close(self) -> None:
        return


class _WindowsJobContainment:
    """Windows Job Object：spawn 时拥有整棵树。

    ``suspend=True`` 时先 `CREATE_SUSPENDED`，assign 后 `NtResumeProcess`，
    消除“孙进程在 assign 前逃逸”的竞态；resume/assign 失败抛
    `_RetrySpawn`（进程尚未执行，可安全重试普通 spawn）。
    ``suspend=False`` 时正常 spawn；assign 失败降级 taskkill（不重试，
    避免命令已执行后重复副作用）。
    """

    def __init__(self, *, suspend: bool) -> None:
        self._api = _win_job_api()
        self._suspend = suspend
        self._job = self._api.kernel32.CreateJobObjectW(None, None)
        if not self._job:
            raise OSError("CreateJobObjectW failed")
        info = self._api.JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = (
            self._api.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        )
        ok = self._api.kernel32.SetInformationJobObject(
            self._job,
            self._api.JobObjectExtendedLimitInformation,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        if not ok:
            self._api.kernel32.CloseHandle(self._job)
            self._job = None
            raise OSError("SetInformationJobObject failed")
        self._proc: subprocess.Popen[Any] | None = None
        self._pid: int | None = None
        self._fallback = False
        self._closed = False

    @property
    def ownership(self) -> str:
        return "taskkill" if self._fallback else "job"

    def spawn_kwargs(self) -> dict[str, Any]:
        flags = (
            NO_WINDOW_FLAGS
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        )
        if self._suspend:
            flags |= getattr(subprocess, "CREATE_SUSPENDED", 0)
        return {"creationflags": flags}

    def after_spawn(self, proc: subprocess.Popen[Any]) -> None:
        self._proc = proc
        self._pid = proc.pid
        access = (
            self._api.PROCESS_SET_QUOTA
            | self._api.PROCESS_TERMINATE
            | self._api.PROCESS_SUSPEND_RESUME
        )
        handle = self._api.kernel32.OpenProcess(access, False, proc.pid)
        if not handle:
            if self._suspend:
                raise _RetrySpawn("OpenProcess failed")
            self._fallback = True
            return
        try:
            if not self._api.kernel32.AssignProcessToJobObject(
                    self._job, handle):
                if self._suspend:
                    raise _RetrySpawn("AssignProcessToJobObject failed")
                self._fallback = True
                return
            if self._suspend:
                status = self._api.ntdll.NtResumeProcess(handle)
                if status != 0:
                    raise _RetrySpawn("NtResumeProcess failed")
        finally:
            self._api.kernel32.CloseHandle(handle)

    def terminate(self) -> None:
        if self._fallback:
            if self._pid is not None:
                _taskkill(self._pid, self._proc)
            return
        if self._job:
            self._api.kernel32.TerminateJobObject(self._job, 1)

    def kill(self) -> None:
        self.terminate()

    def active_count(self) -> int:
        if self._fallback:
            if self._proc is None:
                return 0
            return 0 if self._proc.poll() is not None else 1
        if not self._job:
            return 0
        info = self._api.JOBOBJECT_BASIC_ACCOUNTING_INFORMATION()
        ok = self._api.kernel32.QueryInformationJobObject(
            self._job,
            self._api.JobObjectBasicAccountingInformation,
            ctypes.byref(info),
            ctypes.sizeof(info),
            None,
        )
        return int(info.ActiveProcesses) if ok else 0

    def _image_path(self, handle) -> str:
        try:
            buf = ctypes.create_unicode_buffer(32768)
            size = ctypes.c_ulong(len(buf))
            if self._api.kernel32.QueryFullProcessImageNameW(
                    handle, 0, buf, ctypes.byref(size)):
                return str(buf.value or "")
        except Exception:  # noqa: BLE001
            pass
        return ""

    def descendant_count(self, direct_pid: int) -> int:
        """Job 内除直接子进程之外的活跃 PID 数（不含退出记账滞后）。"""
        if self._fallback:
            if self._proc is None or self._proc.poll() is not None:
                return 0
            return 0 if self._pid == direct_pid else 1
        if not self._job:
            return 0
        info = self._api.JOBOBJECT_BASIC_PROCESS_ID_LIST()
        ok = self._api.kernel32.QueryInformationJobObject(
            self._job,
            self._api.JobObjectBasicProcessIdList,
            ctypes.byref(info),
            ctypes.sizeof(info),
            None,
        )
        if not ok:
            # 查询失败时退回 active_count 并保守减去直接进程。
            return max(0, self.active_count() - 1)
        n = min(int(info.NumberOfProcessIdsInList), 64)
        pids = [int(pid) for pid in info.ProcessIdList[:n]]
        alive = 0
        for pid in pids:
            if pid == int(direct_pid):
                continue
            h = self._api.kernel32.OpenProcess(
                self._api.PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not h:
                continue
            try:
                code = ctypes.c_ulong()
                in_job = ctypes.c_long()
                if not (self._api.kernel32.IsProcessInJob(
                        h, self._job, ctypes.byref(in_job))
                        and bool(in_job.value)):
                    continue
                image = self._image_path(h).lower()
                if image.endswith("conhost.exe") or image.endswith(
                        "openconsole.exe"):
                    # 控制台宿主不是工具后代；并行负载下可能短暂存在。
                    continue
                if (self._api.kernel32.GetExitCodeProcess(
                        h, ctypes.byref(code))
                        and int(code.value) == self._api.STILL_ACTIVE):
                    alive += 1
            finally:
                self._api.kernel32.CloseHandle(h)
        return alive

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._job:
            self._api.kernel32.CloseHandle(self._job)
            self._job = None


#: 内核视为“已死”的进程状态（zombie / dead）。Linux `/proc/<pid>/stat`
#: 的 state 字段：Z = zombie，X/x = dead。它们已不可运行，但进程组仍存在
#: （`killpg(pgid, 0)` 成功）——CI 容器里 PID 1 不回收孤儿时会长期残留。
_PROC_STATE_DEAD = frozenset({"Z", "X", "x"})


def _linux_proc_stat(pid: int) -> tuple[str, int] | None:
    """Linux `/proc/<pid>/stat` → (state, pgrp)；None = 进程不存在/不可读。

    字段格式：`pid (comm) state ppid pgrp ...`——comm 可含空格/括号，
    因此从**最后一个** `)` 切分，避免 comm 内的 `)` 误判列位。
    """
    try:
        with open(f"/proc/{int(pid)}/stat", "rb") as fh:
            raw = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return None
    try:
        fields = raw.rsplit(")", 1)[1].split()
        return fields[0], int(fields[2])
    except (IndexError, ValueError):
        return None


def _proc_group_members(pgid: int) -> list[tuple[int, str]] | None:
    """Linux：进程组 `pgid` 的 (pid, state) 列表。

    None = 无 `/proc`（macOS 等）或无法枚举——调用方走保守 fallback。
    """
    if not os.path.isdir("/proc"):
        return None
    try:
        names = os.listdir("/proc")
    except OSError:
        return None
    members: list[tuple[int, str]] = []
    for name in names:
        if not name.isdigit():
            continue
        stat = _linux_proc_stat(int(name))
        if stat is None:
            continue
        state, pgrp = stat
        if pgrp == pgid:
            members.append((int(name), state))
    return members


class _PosixContainment:
    """POSIX 进程组所有权（Linux / macOS）。"""

    ownership = "process_group"

    def __init__(self) -> None:
        self._pgid: int | None = None

    def spawn_kwargs(self) -> dict[str, Any]:
        return {"start_new_session": True}

    def after_spawn(self, proc: subprocess.Popen[Any]) -> None:
        # start_new_session=True ⇒ 子进程是会话/进程组 leader，pgid == pid。
        self._pgid = proc.pid

    def terminate(self) -> None:
        if self._pgid is None:
            return
        try:
            os.killpg(self._pgid, signal.SIGTERM)
        except ProcessLookupError:
            return
        except OSError as exc:
            warnings.warn(
                f"[进程] killpg(SIGTERM) 失败（pgid={self._pgid}）: {exc}",
                RuntimeWarning,
            )

    def kill(self) -> None:
        if self._pgid is None:
            return
        try:
            os.killpg(self._pgid, signal.SIGKILL)
        except ProcessLookupError:
            return
        except OSError as exc:
            warnings.warn(
                f"[进程] killpg(SIGKILL) 失败（pgid={self._pgid}）: {exc}",
                RuntimeWarning,
            )

    def _group_exists(self) -> bool:
        """进程组是否仍存在（含 zombie——用于快速排除已清空的组）。"""
        if self._pgid is None:
            return False
        try:
            os.killpg(self._pgid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False

    def active_count(self) -> int:
        """存活（非 zombie/dead）的组内进程数。

        Linux 上 `killpg(pgid, 0)` 对只剩僵尸的进程组仍返回成功——
        CI 容器里 PID 1 不回收孤儿子进程时，会把已死后代误报为存活
        （超时/回收测试假红）。有 `/proc` 时按 state 排除 Z/X；
        无 `/proc`（macOS 等）保持原 killpg 语义（安全 fallback：
        宁可多等，不误报清空）。
        """
        if not self._group_exists():
            return 0
        members = _proc_group_members(self._pgid or 0)
        if not members:
            # 无 /proc 或枚举/竞态不可靠——保守报告存活（不提前收口）。
            return 1
        return sum(
            1 for _pid, state in members if state not in _PROC_STATE_DEAD
        )

    def descendant_count(self, direct_pid: int) -> int:
        """组内**非直接进程**数（可含 zombie——“后代存在过”不因回收归零）。

        直接子进程在 `_wait_and_collect` 调用前已被 wait 回收；仍在组内的
        其他 PID 视为后代。无 `/proc` 时回退 `active_count()`（原语义）。
        """
        if not self._group_exists():
            return 0
        members = _proc_group_members(self._pgid or 0)
        if not members:
            return self.active_count()
        return sum(1 for pid, _state in members if pid != int(direct_pid))

    def close(self) -> None:
        return


def _make_containment(suspend: bool) -> _Containment:
    """构造平台后端；Windows Job 不可用则降级 taskkill。"""
    if sys.platform == "win32":
        try:
            return _WindowsJobContainment(suspend=suspend)
        except Exception as exc:  # noqa: BLE001 - 降级必须可见
            warnings.warn(
                f"[进程] Job Object 不可用，降级 taskkill: {exc}",
                RuntimeWarning,
            )
            return _TaskkillContainment()
    return _PosixContainment()


class _Spool:
    """临时输出文件：父子共享写端，读取独立句柄。

    Windows 用 `O_TEMPORARY`（最后一个句柄关闭时删除）；POSIX 读后 `unlink`。
    后代继承写端不会阻塞父进程读取/回收。
    """

    def __init__(self, directory: str | None) -> None:
        self._directory = directory
        self._path: str | None = None
        self._writer: Any = None
        self._reader: Any = None
        self._closed = False

    def open(self) -> None:
        directory = self._directory or tempfile.gettempdir()
        os.makedirs(directory, exist_ok=True)
        fd, path = tempfile.mkstemp(
            prefix="deeparche-shell-", suffix=".log", dir=directory,
        )
        os.close(fd)
        self._path = path
        try:
            if sys.platform == "win32":
                wflags = (
                    os.O_RDWR
                    | getattr(os, "O_BINARY", 0)
                    | getattr(os, "O_TEMPORARY", 0)
                )
                self._writer = os.fdopen(os.open(path, wflags), "w+b")
                rflags = (
                    os.O_RDONLY
                    | getattr(os, "O_BINARY", 0)
                    | getattr(os, "O_TEMPORARY", 0)
                )
                self._reader = os.fdopen(os.open(path, rflags), "rb")
            else:
                self._writer = open(path, "w+b")
                self._reader = open(path, "rb")
        except BaseException:
            self.close()
            raise

    @property
    def writer(self) -> Any:
        return self._writer

    def close_writer(self) -> None:
        if self._writer is not None:
            try:
                self._writer.close()
            except OSError:
                pass
            self._writer = None

    def size(self) -> int:
        if self._path is None:
            return 0
        try:
            return os.path.getsize(self._path)
        except OSError:
            return 0

    def read_text(
        self,
        limit: int,
        preferred_encoding: str,
    ) -> tuple[str, bool, bool]:
        """读取有界快照；返回 (text, truncated, encoding_fallback)。"""
        if self._reader is None:
            return "", False, False
        try:
            self._reader.seek(0)
            data = self._reader.read(limit + 1)
        except OSError:
            return "", False, False
        truncated = len(data) > limit
        if truncated:
            data = data[:limit]
        text, fallback = decode_bytes(data, preferred_encoding)
        text = normalize_newlines(text)
        if truncated:
            text += "\n[输出超过单次捕获上限，已截断]"
        return text, truncated, fallback

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.close_writer()
        if self._reader is not None:
            try:
                self._reader.close()
            except OSError:
                pass
            self._reader = None
        if self._path is not None:
            try:
                os.unlink(self._path)
            except OSError:
                # Windows O_TEMPORARY 已自动删除；POSIX 失败说明有异常持有者。
                if sys.platform != "win32":
                    warnings.warn(
                        f"[进程] 临时输出清理失败: {self._path}",
                        RuntimeWarning,
                    )
            self._path = None


def decode_bytes(
    data: bytes,
    preferred_encoding: str = "utf-8",
) -> tuple[str, bool]:
    """按字节解码一次：preferred → UTF-8 → GBK/locale → replace。

    返回 (text, used_fallback)。**绝不重跑命令**。
    """
    if not data:
        return "", False
    candidates: list[str] = []
    preferred = (preferred_encoding or "utf-8").strip()
    if preferred.lower() not in ("utf-8", "utf8"):
        candidates.append(preferred)
    candidates.append("utf-8")
    if sys.platform == "win32":
        candidates.extend(["gbk", "cp936"])
    else:
        try:
            candidates.append(locale.getpreferredencoding(False))
        except Exception:  # noqa: BLE001 - locale 不可用不阻断
            pass

    seen: set[str] = set()
    for encoding in candidates:
        key = encoding.lower()
        if key in seen:
            continue
        seen.add(key)
        try:
            text = data.decode(encoding)
            return text, key not in ("utf-8", "utf8")
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("utf-8", errors="replace"), True


def normalize_newlines(text: str) -> str:
    """CRLF → LF；孤立 CR 保留（进度条/回车重写依赖它）。"""
    return text.replace("\r\n", "\n")


#: 强杀后仍未退出的直接子进程（下次 run 从前台 reaper 再 poll）。
_RESIDUAL_LOCK = threading.Lock()
_RESIDUAL: list[subprocess.Popen[Any]] = []
_RESIDUAL_MAX = 64


def _reap_residuals() -> None:
    """有界回收未退出的 Popen（POSIX 僵尸 / Windows 句柄）。"""
    with _RESIDUAL_LOCK:
        pending = list(_RESIDUAL)
        _RESIDUAL.clear()
    keep: list[subprocess.Popen[Any]] = []
    for proc in pending:
        try:
            if proc.poll() is None:
                keep.append(proc)
        except Exception:  # noqa: BLE001 - 已损坏的 Popen 不再持有
            continue
    if keep:
        with _RESIDUAL_LOCK:
            _RESIDUAL.extend(keep[:_RESIDUAL_MAX])
        if len(keep) > _RESIDUAL_MAX:
            warnings.warn(
                f"[进程] 残留进程超过 {_RESIDUAL_MAX} 个，请检查命令",
                RuntimeWarning,
            )


def _wait_bounded(proc: subprocess.Popen[Any], timeout: float) -> bool:
    """有界等待直接子进程退出（poll 轮询；绝不无限 wait）。"""
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        try:
            if proc.poll() is not None:
                return True
        except Exception:  # noqa: BLE001 - 视为已退出/不可回收
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


def _wait_group_bounded(containment: _Containment, timeout: float) -> bool:
    """有界等待进程组/Job 清空。"""
    deadline = time.monotonic() + max(0.0, timeout)
    while containment.active_count() > 0:
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)
    return True


class ProcessHandle:
    """运行中进程的取消/终止句柄（可放入工具取消注册集）。"""

    def __init__(
        self,
        proc: subprocess.Popen[Any],
        containment: _Containment,
        cancel_event: threading.Event,
    ) -> None:
        self.proc = proc
        self._containment = containment
        self._cancel_event = cancel_event
        self._lock = threading.Lock()
        self._terminated = False

    def cancel(self) -> None:
        """协作取消：置事件 + 终止所有权域。"""
        self._cancel_event.set()
        self.terminate()

    def terminate(self) -> None:
        with self._lock:
            if self._terminated:
                return
            self._terminated = True
        try:
            self._containment.terminate()
        except Exception as exc:  # noqa: BLE001 - 失败必须可见
            warnings.warn(f"[进程] terminate 失败: {exc}", RuntimeWarning)

    def kill(self) -> None:
        try:
            self._containment.kill()
        except Exception as exc:  # noqa: BLE001
            warnings.warn(f"[进程] kill 失败: {exc}", RuntimeWarning)

    def close(self) -> None:
        try:
            self._containment.close()
        except Exception as exc:  # noqa: BLE001
            warnings.warn(f"[进程] close 失败: {exc}", RuntimeWarning)


class ProcessSupervisor:
    """前台进程执行器（唯一实现；shell/sandbox 共用）。"""

    def __init__(
        self,
        *,
        spool_dir: str | None = None,
        disk_limit_bytes: int = DEFAULT_DISK_LIMIT_BYTES,
        capture_limit_bytes: int | None = None,
        poll_s: float = DEFAULT_POLL_S,
    ) -> None:
        self.spool_dir = spool_dir
        self.disk_limit_bytes = max(1, int(disk_limit_bytes))
        self.capture_limit_bytes = max(
            1, int(capture_limit_bytes or disk_limit_bytes),
        )
        self.poll_s = max(0.01, float(poll_s))

    def run_foreground(
        self,
        cmd: list[str],
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        timeout: float | None = None,
        registry: set | None = None,
        on_spawn: Callable[[ProcessHandle], None] | None = None,
        preferred_encoding: str = "utf-8",
    ) -> ProcessResult:
        """执行有限命令；完成权威 = 直接子进程退出。

        ``timeout <= 0`` / ``None`` = 不限（显式语义）。
        """
        if isinstance(cmd, str):
            raise TypeError("cmd 必须是参数列表（禁止 shell=True 字符串）")
        _reap_residuals()
        effective_timeout = None if not timeout or timeout <= 0 else float(timeout)
        start = time.monotonic()
        cancel_event = threading.Event()

        for attempt in range(2):
            out_spool = _Spool(self.spool_dir)
            err_spool = _Spool(self.spool_dir)
            containment: _Containment | None = None
            proc: subprocess.Popen[Any] | None = None
            try:
                out_spool.open()
                err_spool.open()
                containment = _make_containment(suspend=(attempt == 0))
                proc = self._spawn(
                    cmd, cwd, env, containment,
                    out_spool.writer, err_spool.writer,
                )
                out_spool.close_writer()
                err_spool.close_writer()
                try:
                    containment.after_spawn(proc)
                except _RetrySpawn:
                    # 进程仍 suspended（命令尚未执行）——安全重试普通 spawn。
                    self._kill_process(proc, containment)
                    containment.close()
                    out_spool.close()
                    err_spool.close()
                    continue
                except BaseException:
                    self._kill_process(proc, containment)
                    raise
                return self._wait_and_collect(
                    proc, containment, out_spool, err_spool,
                    cancel_event, registry, on_spawn,
                    effective_timeout, start, preferred_encoding,
                )
            except BaseException:
                if proc is not None and proc.poll() is None:
                    self._kill_process(proc, containment)
                if containment is not None:
                    containment.close()
                out_spool.close()
                err_spool.close()
                raise

        # 两次 suspend/assign 都失败（仅 Windows）：显式 taskkill 兜底。
        out_spool = _Spool(self.spool_dir)
        err_spool = _Spool(self.spool_dir)
        containment = _TaskkillContainment()
        proc = None
        try:
            out_spool.open()
            err_spool.open()
            proc = self._spawn(
                cmd, cwd, env, containment,
                out_spool.writer, err_spool.writer,
            )
            out_spool.close_writer()
            err_spool.close_writer()
            containment.after_spawn(proc)
            return self._wait_and_collect(
                proc, containment, out_spool, err_spool,
                cancel_event, registry, on_spawn,
                effective_timeout, start, preferred_encoding,
            )
        except BaseException:
            if proc is not None and proc.poll() is None:
                self._kill_process(proc, containment)
            containment.close()
            out_spool.close()
            err_spool.close()
            raise

    def spawn_background(
        self,
        cmd: list[str],
        *,
        cwd: str | None,
        env: dict[str, str] | None,
        log_path: str,
        ready_timeout: float = 0.0,
        max_log_bytes: int = DEFAULT_DISK_LIMIT_BYTES,
        proc_id: str = "",
    ) -> "BackgroundProcess":
        """启动常驻进程（不等待生命周期；返回可查询/停止的句柄）。

        ``ready_timeout`` 只用于“启动即刻失败”探测：等待该时长；
        进程仍在运行 = 视为启动成功；已退出 = 返回 exited（调用方报错）。
        这不是健康检查；真正的就绪探测由命令自身/后续 status 负责。
        """
        if isinstance(cmd, str):
            raise TypeError("cmd 必须是参数列表（禁止 shell=True 字符串）")
        os.makedirs(os.path.dirname(log_path) or ".", exist_ok=True)

        for attempt in range(2):
            containment: _Containment | None = None
            proc: subprocess.Popen[Any] | None = None
            log_file = None
            try:
                containment = _make_containment(suspend=(attempt == 0))
                log_file = open(log_path, "wb")
                proc = self._spawn(
                    cmd, cwd, env, containment, log_file, subprocess.STDOUT,
                )
                log_file.close()
                log_file = None
                try:
                    containment.after_spawn(proc)
                except _RetrySpawn:
                    self._kill_process(proc, containment)
                    containment.close()
                    continue
                except BaseException:
                    self._kill_process(proc, containment)
                    raise
                bg = BackgroundProcess(
                    proc_id or f"proc-{id(proc):x}",
                    proc,
                    containment,
                    log_path,
                    max_log_bytes,
                )
                if ready_timeout and ready_timeout > 0:
                    if _wait_bounded(proc, float(ready_timeout)):
                        bg.refresh()
                return bg
            except BaseException:
                if log_file is not None:
                    try:
                        log_file.close()
                    except OSError:
                        pass
                if proc is not None and proc.poll() is None:
                    self._kill_process(proc, containment)
                if containment is not None:
                    containment.close()
                raise

        # 两次 suspend/assign 都失败（仅 Windows）：taskkill 兜底。
        containment = _TaskkillContainment()
        log_file = open(log_path, "wb")
        try:
            proc = self._spawn(
                cmd, cwd, env, containment, log_file, subprocess.STDOUT,
            )
            log_file.close()
            log_file = None
            containment.after_spawn(proc)
            bg = BackgroundProcess(
                proc_id or f"proc-{id(proc):x}",
                proc,
                containment,
                log_path,
                max_log_bytes,
            )
            if ready_timeout and ready_timeout > 0:
                if _wait_bounded(proc, float(ready_timeout)):
                    bg.refresh()
            return bg
        except BaseException:
            if log_file is not None:
                log_file.close()
            if proc is not None and proc.poll() is None:
                self._kill_process(proc, containment)
            containment.close()
            raise

    def _spawn(
        self,
        cmd: list[str],
        cwd: str | None,
        env: dict[str, str] | None,
        containment: _Containment,
        stdout: Any,
        stderr: Any,
    ) -> subprocess.Popen[Any]:
        kwargs = containment.spawn_kwargs()
        flags = kwargs.get("creationflags", NO_WINDOW_FLAGS)
        if sys.platform == "win32":
            return subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=stdout,
                stderr=stderr,
                cwd=cwd,
                env=env,
                text=False,
                close_fds=True,
                creationflags=flags,
            )
        return subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=stdout,
            stderr=stderr,
            cwd=cwd,
            env=env,
            text=False,
            close_fds=True,
            creationflags=flags,
            start_new_session=bool(kwargs.get("start_new_session", False)),
        )

    def _wait_and_collect(
        self,
        proc: subprocess.Popen[Any],
        containment: _Containment,
        out_spool: _Spool,
        err_spool: _Spool,
        cancel_event: threading.Event,
        registry: set | None,
        on_spawn: Callable[[ProcessHandle], None] | None,
        timeout: float | None,
        start: float,
        preferred_encoding: str,
    ) -> ProcessResult:
        handle = ProcessHandle(proc, containment, cancel_event)
        cancel_callback = handle.cancel
        if registry is not None:
            registry.add(cancel_callback)
        try:
            if on_spawn is not None:
                on_spawn(handle)

            timed_out = False
            cancelled = False
            output_exceeded = False
            deadline = None if timeout is None else time.monotonic() + timeout
            while True:
                if cancel_event.is_set():
                    cancelled = True
                    break
                if deadline is not None and time.monotonic() >= deadline:
                    timed_out = True
                    break
                if (out_spool.size() + err_spool.size()) > self.disk_limit_bytes:
                    output_exceeded = True
                    break
                wait_for = self.poll_s
                if deadline is not None:
                    wait_for = min(
                        wait_for, max(0.0, deadline - time.monotonic()),
                    )
                try:
                    proc.wait(timeout=wait_for)
                    # 取消可能在 wait 返回前一瞬触发；退出后补判，
                    # 避免把“被取消”误报成普通非零退出。
                    if cancel_event.is_set():
                        cancelled = True
                    break
                except subprocess.TimeoutExpired:
                    continue

            if timed_out or cancelled or output_exceeded:
                handle.terminate()
                if not _wait_bounded(proc, KILL_GRACE_S):
                    handle.kill()
                    _wait_bounded(proc, KILL_WAIT_S)

            # 只把“直接进程之外”的活跃 Job PID 计为后代；
            # 避免 Job 对刚退出直接进程的记账滞后被误报为 descendant。
            descendants = containment.descendant_count(proc.pid)
            if descendants > 0:
                handle.terminate()
                _wait_group_bounded(containment, 2.0)
                if containment.descendant_count(proc.pid) > 0:
                    handle.kill()
                    _wait_group_bounded(containment, 2.0)

            exit_code = proc.poll()
            direct_alive = exit_code is None
            residual: tuple[int, ...] = ()
            if direct_alive:
                residual = (proc.pid,)
                with _RESIDUAL_LOCK:
                    if len(_RESIDUAL) < _RESIDUAL_MAX:
                        _RESIDUAL.append(proc)

            stdout, out_truncated, out_fallback = out_spool.read_text(
                self.capture_limit_bytes, preferred_encoding,
            )
            stderr, err_truncated, err_fallback = err_spool.read_text(
                self.capture_limit_bytes, preferred_encoding,
            )
            return ProcessResult(
                exit_code=exit_code,
                stdout=stdout,
                stderr=stderr,
                timed_out=timed_out,
                cancelled=cancelled,
                output_exceeded=output_exceeded,
                descendants_terminated=descendants,
                residual_pids=residual,
                ownership=containment.ownership,
                encoding_fallback=out_fallback or err_fallback,
                duration_s=time.monotonic() - start,
            )
        finally:
            if registry is not None:
                registry.discard(cancel_callback)
            handle.close()
            out_spool.close()
            err_spool.close()

    def _kill_process(
        self,
        proc: subprocess.Popen[Any],
        containment: _Containment | None,
    ) -> None:
        """spawn 失败/重试路径的快速清理。"""
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
            _wait_bounded(proc, KILL_GRACE_S)
        if containment is not None:
            try:
                containment.kill()
            except Exception:  # noqa: BLE001
                pass
            containment.close()



class BackgroundProcess:
    """常驻进程句柄（进程所有权保留在 Job/进程组，直到 stop/stop_all）。"""

    def __init__(
        self,
        proc_id: str,
        proc: subprocess.Popen[Any],
        containment: _Containment,
        log_path: str,
        max_log_bytes: int,
    ) -> None:
        self.id = proc_id
        self._proc = proc
        self._containment = containment
        self.log_path = log_path
        self._max_log_bytes = max(1, int(max_log_bytes))
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._status = "running"
        self._exit_code: int | None = None
        self._started_at = time.time()
        self._ended_at: float | None = None
        self._thread = threading.Thread(
            target=self._monitor, daemon=True, name=f"deeparche-{proc_id}",
        )
        self._thread.start()

    def _log_size(self) -> int:
        try:
            return os.path.getsize(self.log_path)
        except OSError:
            return 0

    def _append_marker(self, text: str) -> None:
        try:
            with open(self.log_path, "ab") as fh:
                fh.write(text.encode("utf-8", errors="replace"))
        except OSError:
            pass

    def _terminate(self) -> None:
        try:
            self._containment.terminate()
        except Exception as exc:  # noqa: BLE001
            warnings.warn(f"[进程] background terminate 失败: {exc}",
                          RuntimeWarning)
        if not _wait_bounded(self._proc, 2.0):
            try:
                self._containment.kill()
            except Exception as exc:  # noqa: BLE001
                warnings.warn(f"[进程] background kill 失败: {exc}",
                              RuntimeWarning)
            _wait_bounded(self._proc, 5.0)
        try:
            self._containment.close()
        except Exception:  # noqa: BLE001
            pass

    def refresh(self) -> None:
        """把直接进程退出同步到 status（monitor 之外的即时查询）。"""
        if self._status != "running":
            return
        rc = self._proc.poll()
        if rc is None:
            return
        with self._lock:
            if self._status == "running":
                self._status = "exited"
                self._exit_code = rc
                self._ended_at = time.time()

    def _monitor(self) -> None:
        while not self._stop_event.wait(0.2):
            self.refresh()
            if self._status != "running":
                return
            if self._log_size() > self._max_log_bytes:
                with self._lock:
                    self._status = "output_exceeded"
                    self._ended_at = time.time()
                self._append_marker(
                    "\n[输出超过上限，进程已终止；请用 process_output 查看尾部]\n",
                )
                self._terminate()
                return

    def snapshot(self) -> dict[str, Any]:
        self.refresh()
        with self._lock:
            status = self._status
            exit_code = self._exit_code
            started = self._started_at
            ended = self._ended_at
        active = self._containment.active_count()
        return {
            "id": self.id,
            "pid": self._proc.pid,
            "status": status,
            "exit_code": exit_code,
            "active_processes": active,
            "log_path": self.log_path,
            "duration_s": round((ended or time.time()) - started, 3),
        }

    def output_tail(self, *, lines: int = 200,
                    max_bytes: int = 64 * 1024) -> tuple[str, bool]:
        size = self._log_size()
        start = max(0, size - max(1, int(max_bytes)))
        try:
            with open(self.log_path, "rb") as fh:
                fh.seek(start)
                data = fh.read()
        except OSError:
            return "", False
        text, _fallback = decode_bytes(data)
        text = normalize_newlines(text)
        truncated = start > 0
        if lines and lines > 0:
            text = "\n".join(text.splitlines()[-int(lines):])
        return text, truncated

    def stop(self) -> dict[str, Any]:
        self._stop_event.set()
        self._terminate()
        with self._lock:
            if self._status != "output_exceeded":
                self._status = "stopped"
            self._ended_at = time.time()
        self._thread.join(timeout=1.0)
        return self.snapshot()


class ProcessRegistry:
    """会话/工作区级常驻进程表（单源；进程所有权留在 Job/进程组）。"""

    def __init__(
        self,
        *,
        work_dir: str,
        log_dir: str | None = None,
        supervisor: ProcessSupervisor | None = None,
    ) -> None:
        self.work_dir = os.path.abspath(work_dir)
        self.log_dir = os.path.abspath(log_dir or tempfile.gettempdir())
        self._supervisor = supervisor or ProcessSupervisor()
        self._lock = threading.RLock()
        self._seq = 0
        self._items: dict[str, BackgroundProcess] = {}
        # 进程归属（2026-10-21 B2）：registry 仍按工作区共享，但每个进程带
        # owner（runtime / 子代理）。list/get/stop/stop_all 可按 owner 过滤；
        # owner=None = 全工作区（CLI 退出/兼容管理面）。
        self._owners: dict[str, str] = {}

    def start(
        self,
        cmd: list[str],
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        ready_timeout: float = 0.0,
        max_log_bytes: int = DEFAULT_DISK_LIMIT_BYTES,
        owner: str | None = None,
    ) -> BackgroundProcess:
        os.makedirs(self.log_dir, exist_ok=True)
        with self._lock:
            self._seq += 1
            proc_id = f"proc-{self._seq}"
        log_path = os.path.join(self.log_dir, f"{proc_id}.log")
        bg = self._supervisor.spawn_background(
            cmd,
            cwd=cwd,
            env=env,
            log_path=log_path,
            ready_timeout=ready_timeout,
            max_log_bytes=max_log_bytes,
            proc_id=proc_id,
        )
        with self._lock:
            self._items[proc_id] = bg
            self._owners[proc_id] = owner or ""
        return bg

    def get(self, proc_id: str, *, owner: str | None = None) -> BackgroundProcess | None:
        with self._lock:
            if owner is not None and self._owners.get(proc_id) != owner:
                return None
            return self._items.get(proc_id)

    def list(self, *, owner: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            items = [
                bg for proc_id, bg in self._items.items()
                if owner is None or self._owners.get(proc_id) == owner
            ]
        return [bg.snapshot() for bg in items]

    def stop(self, proc_id: str, *, owner: str | None = None) -> dict[str, Any] | None:
        bg = self.get(proc_id, owner=owner)
        if bg is None:
            return None
        return bg.stop()

    def stop_all(self, *, owner: str | None = None) -> None:
        with self._lock:
            if owner is None:
                items = list(self._items.values())
                self._items.clear()
                self._owners.clear()
            else:
                ids = [pid for pid, who in self._owners.items() if who == owner]
                items = [self._items.pop(pid) for pid in ids if pid in self._items]
                for pid in ids:
                    self._owners.pop(pid, None)
        for bg in items:
            try:
                bg.stop()
            except Exception as exc:  # noqa: BLE001
                warnings.warn(f"[进程] stop_all 失败（{bg.id}）: {exc}",
                              RuntimeWarning)

    def is_empty(self) -> bool:
        with self._lock:
            return not self._items


_REGISTRIES: dict[str, ProcessRegistry] = {}
_REGISTRY_LOCK = threading.Lock()


def get_process_registry(
    work_dir: str,
    log_dir: str | None = None,
) -> ProcessRegistry:
    """按工作区取常驻进程表（单源；同 workspace 的多会话共享）。"""
    key = os.path.normcase(os.path.abspath(work_dir))
    with _REGISTRY_LOCK:
        reg = _REGISTRIES.get(key)
        if reg is None:
            reg = ProcessRegistry(work_dir=work_dir, log_dir=log_dir)
            _REGISTRIES[key] = reg
        return reg


def stop_all_processes(
    work_dir: str | None = None,
    *,
    owner: str | None = None,
) -> None:
    """停止并移除进程表（CLI 退出 / ProductRuntime.close / atexit）。

    owner 非 None 时只停止该归属的进程，工作区 registry 保留给其他
    runtime；owner=None 保持原语义（整个工作区/全部工作区）。
    """
    with _REGISTRY_LOCK:
        if work_dir is None:
            items = list(_REGISTRIES.values())
            if owner is None:
                _REGISTRIES.clear()
        else:
            key = os.path.normcase(os.path.abspath(work_dir))
            reg = _REGISTRIES.get(key)
            items = [reg] if reg is not None else []
            if owner is None:
                _REGISTRIES.pop(key, None)
    for reg in items:
        try:
            reg.stop_all(owner=owner)
        except Exception as exc:  # noqa: BLE001
            warnings.warn(f"[进程] stop_all_processes 失败: {exc}",
                          RuntimeWarning)
    if owner is not None:
        with _REGISTRY_LOCK:
            for key, reg in list(_REGISTRIES.items()):
                if reg.is_empty():
                    _REGISTRIES.pop(key, None)


@atexit.register
def _stop_all_processes_at_exit() -> None:
    stop_all_processes()
