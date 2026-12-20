"""跨进程 OS 文件锁原语（**单源**——session 租约、输入历史与工作区能力快照共用）。

语义
----
- POSIX 用 ``fcntl.flock``，Windows 用 ``msvcrt.locking``（不新增依赖）；
- 锁由 OS 持有：进程退出/句柄关闭自动释放——**锁文件存在不代表占用**；
- 锁文件至少 1 字节（Windows/Unix 都需要可锁区域）；
- 加锁/解锁只操作锁文件本身，不承载业务数据（业务文件由调用方负责）。

本模块只提供 OS 原语与有界等待，不解释 session/输入历史语义：

- ``ensure_lock_byte`` / ``try_lock`` / ``unlock``：无状态原语（session 租约
  的阻塞/非阻塞语义直接复用）；
- ``FileLock``：有界等待上下文管理器（超时 ``FileLockTimeout``，供输入历史、
  工作区能力快照等需要"有限等待、失败可见"的调用方使用——后者是 work_dir
  级共享状态的跨进程串行锁）。

边界
----
- 不做网络文件系统/跨主机强一致承诺；
- 不把锁文件当占用判据——只以 OS 锁结果为准。
"""

from __future__ import annotations

import errno
import os
import time
from pathlib import Path
from typing import BinaryIO

__all__ = [
    "FileLockError",
    "FileLockTimeout",
    "FileLock",
    "DEFAULT_LOCK_POLL_INTERVAL_S",
    "ensure_lock_byte",
    "try_lock",
    "unlock",
]

#: 有界等待的轮询间隔（秒）——内部实现细节，不是对外配置项。
DEFAULT_LOCK_POLL_INTERVAL_S = 0.02

#: 锁文件创建/初始化阶段视为"瞬时占用"的 Windows 错误码（与 `core.atomic` 同口径）。
_TRANSIENT_INIT_WINERRORS = (5, 32)


def _is_transient_init_error(exc: OSError) -> bool:
    """锁文件创建/初始化阶段的**瞬时**错误（占用/拒绝访问类）。

    Windows 上杀软实时扫描、索引器或并发创建者会短暂持有新文件，表现为
    ``PermissionError`` / ``[WinError 5]`` / ``[WinError 32]``；这类错误在
    timeout 内有界重试。其他 OSError（磁盘满、路径非法…）是永久错误，立即上抛。
    """
    if isinstance(exc, PermissionError) or exc.errno == errno.EACCES:
        return True
    return getattr(exc, "winerror", None) in _TRANSIENT_INIT_WINERRORS


class FileLockError(RuntimeError):
    """锁基础设施错误（锁文件不可打开等）——必须可见。"""


class FileLockTimeout(FileLockError):
    """在给定时间内未获得 OS 锁（被其他进程/线程持有）。"""


def ensure_lock_byte(fh: BinaryIO) -> None:
    """Windows/Unix 锁都需要至少 1 字节可锁区域（空文件补 ``\\0``）。"""
    fh.seek(0, os.SEEK_END)
    if fh.tell() == 0:
        fh.write(b"\0")
        fh.flush()


def try_lock(fh: BinaryIO, *, nonblocking: bool) -> bool:
    """尝试获取 OS 排它锁（锁文件第 0 字节）。

    Args:
        fh: 已打开的锁文件句柄（需可 seek/读写）
        nonblocking: True = 立即返回（占用 ⇒ False）；False = 阻塞等待

    Returns:
        True = 成功；False = 被占用（仅 nonblocking 语义）
    """
    if os.name == "nt":
        import msvcrt
        fh.seek(0)
        mode = msvcrt.LK_NBLCK if nonblocking else msvcrt.LK_LOCK
        try:
            msvcrt.locking(fh.fileno(), mode, 1)
            return True
        except OSError:
            return False
    import fcntl
    flags = fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblocking else 0)
    try:
        fcntl.flock(fh.fileno(), flags)
        return True
    except BlockingIOError:
        return False
    except OSError as exc:
        # EAGAIN/EACCES 等占用类错误按 busy；其他错误（磁盘/描述符）向上抛。
        if exc.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
            return False
        raise


def unlock(fh: BinaryIO) -> None:
    """释放 ``try_lock`` 获得的 OS 锁（幂等性由调用方保证）。"""
    if os.name == "nt":
        import msvcrt
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        return
    import fcntl
    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


class FileLock:
    """有界等待的 OS 文件锁（上下文管理器；锁文件残留不阻塞）。

    用法::

        with FileLock(path, timeout=2.0):
            ...  # 排它临界区

    超时 ⇒ ``FileLockTimeout``（不静默跳过、不无限阻塞）；锁文件在 release
    后保留（OS 已释放），残留文件本身不代表占用。
    """

    def __init__(self, path: str | Path, *, timeout: float,
                 poll_interval: float = DEFAULT_LOCK_POLL_INTERVAL_S) -> None:
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
            raise ValueError(f"timeout 必须是数值，实际 {timeout!r}")
        if not timeout > 0:
            raise ValueError(f"timeout 必须 > 0，实际 {timeout!r}")
        if isinstance(poll_interval, bool) or not isinstance(
                poll_interval, (int, float)) or not poll_interval > 0:
            raise ValueError(f"poll_interval 必须 > 0，实际 {poll_interval!r}")
        self._path = Path(path)
        self._timeout = float(timeout)
        self._poll_interval = float(poll_interval)
        self._fh: BinaryIO | None = None

    @property
    def path(self) -> Path:
        return self._path

    @property
    def held(self) -> bool:
        return self._fh is not None

    def acquire(self) -> "FileLock":
        if self._fh is not None:
            return self
        deadline = time.monotonic() + self._timeout
        fh = self._open_with_retry(deadline)
        try:
            while True:
                if try_lock(fh, nonblocking=True):
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise FileLockTimeout(
                        f"等待锁超时（{self._timeout:.2f}s）：{self._path}")
                time.sleep(min(self._poll_interval, remaining))
        except BaseException:
            fh.close()
            raise
        self._fh = fh
        return self

    def _open_with_retry(self, deadline: float) -> BinaryIO:
        """打开并初始化锁文件；瞬时占用错误在 deadline 内有界重试。

        首次创建/补锁字节会被杀软、索引器或并发创建者瞬时拒绝；此时重开
        （句柄状态不可信）并重试。重试耗尽仍抛 ``FileLockError``（带 path），
        永久错误立即抛——不吞错、不无限等待。
        """
        last_exc: OSError | None = None
        while True:
            try:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                fh = open(self._path, "a+b")
            except OSError as exc:
                if not _is_transient_init_error(exc):
                    raise FileLockError(
                        f"无法打开锁文件：{self._path}: {exc}") from exc
                last_exc = exc
            else:
                try:
                    ensure_lock_byte(fh)
                except OSError as exc:
                    fh.close()
                    if not _is_transient_init_error(exc):
                        raise FileLockError(
                            f"无法初始化锁文件：{self._path}: {exc}") from exc
                    last_exc = exc
                else:
                    return fh
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise FileLockError(
                    f"锁文件初始化失败（{self._timeout:.2f}s 内重试耗尽）："
                    f"{self._path}: {last_exc}") from last_exc
            time.sleep(min(self._poll_interval, remaining))

    def release(self) -> None:
        fh, self._fh = self._fh, None
        if fh is None:
            return
        try:
            unlock(fh)
        except OSError:
            # 解锁失败不掩盖已完成的临界区结果；关闭句柄由 OS 兜底释放。
            pass
        finally:
            fh.close()

    def __enter__(self) -> "FileLock":
        return self.acquire()

    def __exit__(self, *exc: object) -> None:
        self.release()
