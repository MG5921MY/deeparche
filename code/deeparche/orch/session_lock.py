"""跨进程会话写租约（RES-089——同一 session 单 writable owner）。

语义
----
- 一个 session 同一时刻只允许一个**可写** owner；
- 锁由 OS 持有（Windows ``msvcrt.locking`` / macOS·Linux ``fcntl.flock``），
  进程退出/句柄关闭由 OS 自动释放——**不以锁文件是否存在判断占用**；
- 锁目录与 writer 元数据集中在 ``sessions/.locks/<safe-sid>/``：
  ``writer.lock``（OS 锁文件）与 ``writer.json``（诊断元数据），**不进入**
  会话内容/copy/fork/sidecar 产物集合；
- 第二个 writable 进程 ``fail-visible``（``SessionBusy``），不自动 takeover；
- ``writer_epoch`` 在正常 release 时 +1；旧租约的写入由 EventJournal guard
  拒绝（调用方必须重新 acquire 并重载最新 events/checkpoint）。

``writer.json`` 只是诊断元数据（pid/host/started_at/session_id/writer_epoch），
不参与锁判定；获取失败时读取它只为错误提示。旧扁平
``<sid>.lock`` / ``<sid>.owner`` 不读取、不迁移。
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import time
import uuid
import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from deeparche.core.atomic import replace_with_retry

__all__ = [
    "SessionBusy", "SessionLeaseError", "SessionLeaseLost",
    "LeaseOwner", "SessionLease", "locks_dir", "lock_path", "owner_path",
    "read_owner", "lease_is_held",
]

#: 中央锁目录名（位于 sessions_dir 根下——不属于任何会话产物集合）。
LOCK_DIRNAME = ".locks"

#: 单个 session 锁目录内的固定角色文件（DEC-000113）。
LOCK_FILENAME = "writer.lock"
OWNER_FILENAME = "writer.json"

#: safe-sid 目录名的最大字符数；更长时用 ``sha256`` 前 32 hex 稳定替换。
MAX_COMPONENT_CHARS = 100

_WINDOWS_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)
_WINDOWS_INVALID_CHARS = frozenset('<>:"|?*')


class SessionLeaseError(RuntimeError):
    """租约基础设施错误（目录/文件不可写等）——必须可见。"""


class SessionLeaseLost(RuntimeError):
    """写入使用了已释放/旧 epoch 的租约——拒绝写入并需要重载。"""


@dataclass(frozen=True)
class LeaseOwner:
    """owner 元数据（纯诊断；不参与锁判定）。"""

    session_id: str
    pid: int
    host: str
    started_at: float
    writer_epoch: int = 0
    released: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "pid": int(self.pid),
            "host": self.host,
            "started_at": float(self.started_at),
            "writer_epoch": int(self.writer_epoch),
            "released": bool(self.released),
        }

    @classmethod
    def from_dict(cls, data: Any) -> "LeaseOwner | None":
        if not isinstance(data, dict):
            return None
        try:
            return cls(
                session_id=str(data.get("session_id") or ""),
                pid=int(data.get("pid") or 0),
                host=str(data.get("host") or ""),
                started_at=float(data.get("started_at") or 0.0),
                writer_epoch=int(data.get("writer_epoch") or 0),
                released=bool(data.get("released") or False),
            )
        except (TypeError, ValueError):
            return None


class SessionBusy(RuntimeError):
    """session 已被其他进程以 writable 身份持有。"""

    def __init__(self, session_id: str, owner: LeaseOwner | None) -> None:
        self.session_id = str(session_id)
        self.owner = owner
        if owner is None:
            detail = "owner 未知（诊断元数据缺失）"
        else:
            detail = (f"pid={owner.pid} host={owner.host or '?'} "
                      f"started_at={owner.started_at or 0:.0f}")
        super().__init__(
            f"会话 {self.session_id} 正在被另一个进程使用（session busy）："
            f"{detail}；不自动抢占，请先结束该进程")


def locks_dir(sessions_dir: str | Path) -> Path:
    """中央锁目录（``sessions/.locks``）。"""
    return Path(sessions_dir) / LOCK_DIRNAME


def _lock_component(session_id: str) -> str:
    """把 session_id 转为**单一路径组件**（``<safe-sid>`` 目录名）。

    - 空 / ``.`` / ``..`` / 路径分隔符 / Windows 非法文件名字符 /
      尾随点或空格 / Windows 保留名 ⇒ ``ValueError``（fail-visible）；
    - 超长（> ``MAX_COMPONENT_CHARS``）⇒ ``sha256`` 前 32 hex 稳定替换；
      原始 session_id 保留在 ``writer.json`` 供诊断。
    """
    sid = str(session_id)
    if not sid:
        raise ValueError("session_id 不能为空")
    if sid in (".", ".."):
        raise ValueError(f"session_id 不能是路径组件 {sid!r}")
    if "/" in sid or "\\" in sid:
        raise ValueError(f"session_id 不能包含路径分隔符：{sid!r}")
    if any(ch in _WINDOWS_INVALID_CHARS or ord(ch) < 32 for ch in sid):
        raise ValueError(f"session_id 包含非法路径字符：{sid!r}")
    if sid[-1] in " .":
        raise ValueError(f"session_id 不能以点或空格结尾：{sid!r}")
    if sid.split(".", 1)[0].rstrip(" .").upper() in _WINDOWS_RESERVED_NAMES:
        raise ValueError(f"session_id 是 Windows 保留名：{sid!r}")
    if len(sid) > MAX_COMPONENT_CHARS:
        return hashlib.sha256(sid.encode("utf-8")).hexdigest()[:32]
    return sid


def _lock_dir(sessions_dir: str | Path, session_id: str) -> Path:
    """单 session 锁目录（``sessions/.locks/<safe-sid>``）。"""
    return locks_dir(sessions_dir) / _lock_component(str(session_id))


def lock_path(sessions_dir: str | Path, session_id: str) -> Path:
    """OS 锁文件路径（``.locks/<safe-sid>/writer.lock``；存在不代表被持有）。"""
    return _lock_dir(sessions_dir, session_id) / LOCK_FILENAME


def owner_path(sessions_dir: str | Path, session_id: str) -> Path:
    """owner 元数据路径（``.locks/<safe-sid>/writer.json``；仅诊断）。"""
    return _lock_dir(sessions_dir, session_id) / OWNER_FILENAME


def read_owner(sessions_dir: str | Path, session_id: str) -> LeaseOwner | None:
    """读取 owner 元数据（只读；损坏/缺失 ⇒ None，不参与锁判定）。"""
    path = owner_path(sessions_dir, session_id)
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    owner = LeaseOwner.from_dict(raw)
    if owner is not None and owner.session_id != str(session_id):
        # 元数据与锁文件不匹配（手工残留/复制）：只当诊断不可用，不据此判定。
        return None
    return owner


def _write_owner(path: Path, owner: LeaseOwner) -> None:
    """原子写 owner 元数据（失败只告警——诊断信息不阻断锁语义）。"""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(
            f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
        tmp.write_text(
            json.dumps(owner.to_dict(), ensure_ascii=False), encoding="utf-8")
        replace_with_retry(tmp, path)
    except OSError as exc:
        warnings.warn(f"[session-lock] owner 元数据写入失败（诊断降级）：{exc}",
                      RuntimeWarning, stacklevel=2)


def _ensure_lock_byte(fh) -> None:
    """Windows/Unix 锁都需要至少 1 字节可锁区域。"""
    fh.seek(0, os.SEEK_END)
    if fh.tell() == 0:
        fh.write(b"\0")
        fh.flush()


def _lock(fh, *, nonblocking: bool) -> bool:
    """尝试获取 OS 排它锁；返回 True=成功 / False=被占用。"""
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
        import errno
        if exc.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
            return False
        raise


def _unlock(fh) -> None:
    if os.name == "nt":
        import msvcrt
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        return
    import fcntl
    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


class SessionLease:
    """一个 session 的 writable OS 租约（持有到 release/进程退出）。"""

    def __init__(self, sessions_dir: Path, session_id: str, fh,
                 *, writer_epoch: int) -> None:
        self.sessions_dir = Path(sessions_dir)
        self.session_id = str(session_id)
        self.writer_epoch = int(writer_epoch)
        self._fh = fh
        self._released = False

    # ---- 获取 / 释放 --------------------------------------------------
    @classmethod
    def acquire(cls, sessions_dir: str | Path, session_id: str, *,
                nonblocking: bool = True) -> "SessionLease":
        """获取排它租约；被占用 ⇒ ``SessionBusy``（不等待/不抢占）。"""
        sid = str(session_id or "")
        if not sid:
            raise ValueError("session_id 不能为空")
        root = Path(sessions_dir)
        path = lock_path(root, sid)          # 先校验 safe-sid（非法 ⇒ ValueError）
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fh = open(path, "a+b")
        except OSError as exc:
            raise SessionLeaseError(
                f"无法打开会话锁文件（{sid}）：{exc}") from exc
        try:
            _ensure_lock_byte(fh)
            if not _lock(fh, nonblocking=nonblocking):
                fh.close()
                raise SessionBusy(sid, read_owner(root, sid))
        except SessionBusy:
            raise
        except OSError:
            fh.close()
            raise
        except BaseException:
            fh.close()
            raise
        prior = read_owner(root, sid)
        epoch = int(prior.writer_epoch) if prior is not None else 0
        lease = cls(root, sid, fh, writer_epoch=epoch)
        _write_owner(owner_path(root, sid), LeaseOwner(
            session_id=sid, pid=os.getpid(), host=socket.gethostname(),
            started_at=time.time(), writer_epoch=epoch, released=False))
        return lease

    @property
    def active(self) -> bool:
        return not self._released and self._fh is not None

    def still_owns(self) -> bool:
        """租约是否仍由本对象持有（写入前 guard）。"""
        return self.active

    def release(self) -> None:
        """释放租约（幂等）：owner epoch +1（正常 release 语义）后解锁关闭。"""
        if self._released:
            return
        self._released = True
        fh, self._fh = self._fh, None
        if fh is None:
            return
        epoch = self.writer_epoch + 1
        self.writer_epoch = epoch
        _write_owner(owner_path(self.sessions_dir, self.session_id), LeaseOwner(
            session_id=self.session_id, pid=os.getpid(),
            host=socket.gethostname(), started_at=time.time(),
            writer_epoch=epoch, released=True))
        try:
            _unlock(fh)
        finally:
            fh.close()

    def __enter__(self) -> "SessionLease":
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()


def lease_is_held(sessions_dir: str | Path, session_id: str) -> bool:
    """只读探测 OS 租约是否被持有（不创建锁目录/文件）。

    实现：对已存在的锁文件尝试非阻塞排它锁；成功 ⇒ 未被持有（立即释放）；
    失败 ⇒ 被持有。锁文件不存在 ⇒ False（不把 stale 文件当占用）。
    """
    path = lock_path(sessions_dir, session_id)
    if not path.is_file():
        return False
    try:
        fh = open(path, "r+b")
    except OSError:
        return False
    try:
        fh.seek(0, os.SEEK_END)
        if fh.tell() == 0:
            return False                 # 无锁区域 ⇒ 不可能被持有
        fh.seek(0)
        if not _lock(fh, nonblocking=True):
            return True
        _unlock(fh)
        return False
    except OSError:
        return False
    finally:
        fh.close()
