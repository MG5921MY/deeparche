"""
输入历史产品编排（workspace-scoped；2026-12-06）。

存储契约：
    <work_dir>/.deeparche/input_history
    JSONL（每一行一个 JSON 字符串；UTF-8；支持多行输入）

职责：
    work_dir 绑定 / 路径解析 / 读取 / 追加 / 清空 / 条数+字节上限 /
    原子追加与重写 / 文件权限（POSIX 0600 best effort）/
    跨进程互斥（OS 文件锁，锁覆盖 read-modify-write）。

不负责：
    prompt_toolkit、CLI 展示、API 参数校验、渠道 UI。
    不写 session / EventLog / 模型上下文；不读取旧包目录历史文件。
"""

from __future__ import annotations

import json
import math
import os
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path

from deeparche.core.atomic import replace_with_retry
from deeparche.core.file_lock import FileLock, FileLockError
from deeparche.product.orch import paths

__all__ = [
    "InputHistoryError",
    "InputHistoryService",
    "DEFAULT_INPUT_HISTORY_LOCK_TIMEOUT",
    "MIN_INPUT_HISTORY_LOCK_TIMEOUT",
    "MAX_INPUT_HISTORY_LOCK_TIMEOUT",
]

#: 输入历史跨进程锁有界等待（秒）——默认/范围单源（配置 `[display]
#: input_history_lock_timeout` 复用本处常量；不在业务代码散落字面量）。
DEFAULT_INPUT_HISTORY_LOCK_TIMEOUT = 2.0
MIN_INPUT_HISTORY_LOCK_TIMEOUT = 0.05
MAX_INPUT_HISTORY_LOCK_TIMEOUT = 30.0

#: 同一历史文件的进程内锁（服务实例可跨 API/CLI 各建一个——
#: 锁按路径共享，避免两个实例同时重写同一文件）。
_FILE_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


def _file_lock(path: Path) -> threading.Lock:
    key = str(path)
    with _LOCKS_GUARD:
        lock = _FILE_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _FILE_LOCKS[key] = lock
        return lock


def _chmod_0600(path: Path) -> None:
    """POSIX 0600 best effort（Windows 不承诺 ACL）。"""
    if os.name == "nt":
        return
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


class InputHistoryError(RuntimeError):
    """输入历史不可读/写入失败/格式损坏（fail-visible——不静默修复）。"""


class InputHistoryService:
    """工作区级输入历史（唯一文件真源）。

    Args:
        work_dir: 工作区根目录（文件固定在 `<work_dir>/.deeparche/input_history`）
        max_entries: 最多保留条数（> 0）
        max_bytes: 文件字节上限（> 0；按 UTF-8 JSONL 编码计算）
        lock_timeout: 跨进程锁有界等待秒数（0.05..30.0；默认 2.0）
    """

    def __init__(self, work_dir: str | Path, *, max_entries: int = 200,
                 max_bytes: int = 1048576,
                 lock_timeout: float = DEFAULT_INPUT_HISTORY_LOCK_TIMEOUT) -> None:
        if not isinstance(max_entries, int) or max_entries <= 0:
            raise ValueError(f"max_entries 必须 > 0，实际 {max_entries!r}")
        if not isinstance(max_bytes, int) or max_bytes <= 0:
            raise ValueError(f"max_bytes 必须 > 0，实际 {max_bytes!r}")
        if isinstance(lock_timeout, bool) or not isinstance(
                lock_timeout, (int, float)):
            raise ValueError(f"lock_timeout 必须是数值，实际 {lock_timeout!r}")
        timeout = float(lock_timeout)
        if not math.isfinite(timeout) or not (
                MIN_INPUT_HISTORY_LOCK_TIMEOUT <= timeout
                <= MAX_INPUT_HISTORY_LOCK_TIMEOUT):
            raise ValueError(
                "lock_timeout 必须在 "
                f"{MIN_INPUT_HISTORY_LOCK_TIMEOUT}..{MAX_INPUT_HISTORY_LOCK_TIMEOUT} "
                f"秒之间，实际 {lock_timeout!r}")
        self._work_dir = Path(work_dir).expanduser().resolve()
        self._max_entries = max_entries
        self._max_bytes = max_bytes
        self._lock_timeout = timeout
        self._path = paths.local_path(
            self._work_dir, paths.INPUT_HISTORY_FILENAME)
        self._lock_path = paths.local_path(
            self._work_dir, paths.INPUT_HISTORY_LOCK_FILENAME)
        self._lock = _file_lock(self._path)

    @property
    def max_entries(self) -> int:
        """条数硬上限（`BoundedView.bound` 的单源；不是分页预算）。"""
        return int(self._max_entries)

    def load(self, limit: int | None = None) -> list[str]:
        """读取历史（时间顺序）。文件不存在 → []；损坏 → InputHistoryError。"""
        with self._locked():
            entries = self._read_entries()
        if limit is None:
            return entries
        if limit <= 0:
            return []
        return entries[-limit:]

    def append(self, text: str) -> None:
        """追加一条历史（空输入不记录；保留原始文本与换行）。"""
        if not isinstance(text, str):
            raise TypeError(f"text 必须是 str，实际 {type(text).__name__}")
        if not text:
            return
        with self._locked():
            entries = self._read_entries()
            entries.append(text)
            if self._trim(entries):
                self._write_entries(entries)
            else:
                self._append_line(text)

    def clear(self) -> None:
        """清空历史（文件不存在视为已清空）。"""
        with self._locked():
            try:
                self._path.unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                raise InputHistoryError(
                    f"输入历史清空失败：{self._path}: {exc}") from exc

    @contextmanager
    def _locked(self):
        """进程内线程锁 → 跨进程 OS 文件锁（顺序固定）。

        锁覆盖整段读/改/写；跨进程等待有界（`lock_timeout`），超时
        fail-visible（`InputHistoryError`），不静默跳过。
        """
        try:
            with self._lock:
                with FileLock(self._lock_path,
                              timeout=self._lock_timeout):
                    yield
        except FileLockError as exc:
            raise InputHistoryError(
                f"输入历史锁获取失败：{self._lock_path}: {exc}") from exc

    # ------------------------------------------------------------ 内部实现
    def _read_entries(self) -> list[str]:
        if not self._path.exists():
            return []
        try:
            raw = self._path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise InputHistoryError(
                f"输入历史不可读：{self._path}: {exc}") from exc
        entries: list[str] = []
        for line_no, line in enumerate(raw.splitlines(), 1):
            if not line.strip():
                raise InputHistoryError(
                    f"输入历史格式损坏（第 {line_no} 行为空）：{self._path}")
            try:
                value = json.loads(line)
            except json.JSONDecodeError as exc:
                raise InputHistoryError(
                    f"输入历史格式损坏（第 {line_no} 行）："
                    f"{self._path}: {exc}") from exc
            if not isinstance(value, str):
                raise InputHistoryError(
                    f"输入历史格式损坏（第 {line_no} 行不是字符串）："
                    f"{self._path}")
            entries.append(value)
        return entries

    @staticmethod
    def _encode(entries: list[str]) -> bytes:
        return "".join(
            json.dumps(entry, ensure_ascii=False) + "\n"
            for entry in entries).encode("utf-8")

    def _trim(self, entries: list[str]) -> bool:
        """按条数/字节上限删除最旧记录；返回是否发生删除。"""
        removed = False
        while entries and (
                len(entries) > self._max_entries
                or len(self._encode(entries)) > self._max_bytes):
            entries.pop(0)
            removed = True
        return removed

    def _append_line(self, text: str) -> None:
        data = self._encode([text])
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            needs_newline = False
            if self._path.exists() and self._path.stat().st_size:
                with open(self._path, "rb") as f:
                    f.seek(-1, os.SEEK_END)
                    needs_newline = f.read(1) != b"\n"
            with open(self._path, "ab") as f:
                if needs_newline:
                    f.write(b"\n")
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
        except OSError as exc:
            raise InputHistoryError(
                f"输入历史追加失败：{self._path}: {exc}") from exc
        _chmod_0600(self._path)

    def _write_entries(self, entries: list[str]) -> None:
        """原子重写（同目录临时文件 + 有界重试替换）。"""
        payload = self._encode(entries)
        tmp: Path | None = None
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                prefix=f".{self._path.name}.", suffix=".tmp",
                dir=str(self._path.parent))
            tmp = Path(tmp_name)
            with os.fdopen(fd, "wb") as f:
                f.write(payload)
                f.flush()
                os.fsync(f.fileno())
            _chmod_0600(tmp)
            # Windows 瞬时占用：单源有界重试（core.atomic）。
            replace_with_retry(tmp, self._path)
        except OSError as exc:
            raise InputHistoryError(
                f"输入历史写入失败：{self._path}: {exc}") from exc
        finally:
            if tmp is not None and tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
        _chmod_0600(self._path)
