"""对话输入附件（T6 / PLAN-000406 §15.8 / ANALYSIS-000013）。

语义边界（**不是文件管理器**）：

- `InputAttachmentRef` 是附件身份；用户文本不是身份，也**不反向解析**；
- 落盘 `<sessions>/<session_id>/attachments/uploads/<attachment_id>/<safe_name>`；
- `TurnInput.attachments` 的顺序就是用户选择顺序；
- 模型可见文本路径块只由结构化 ref 渲染一次（所有附件默认路径块）；
- `attachment_media="auto"` 时在 turn 组装期按模型 capabilities 生成
  media_parts（路径块保留；不支持的 modality 回退路径块，不伪造 media part）；
- 默认不自动清理（`auto_cleanup=false`、TTL/大小/数量 0 = 不设限）；
- bound 永不自动删；附件位于会话目录内，`session.delete` 随会话产物一并清理；
- `cleanup` 显式、默认 dry_run、`confirm=True` 才执行。

本模块只依赖 core 与产品配置/路径单源；不 import product.api / product.cli，
不复制 Turn/InputQueue/EventLog 业务。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import time
import uuid
import warnings
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from deeparche.core.atomic import replace_with_retry
from deeparche.core.file_lock import FileLock, FileLockError
from deeparche.core.media import mime_for_path, modality_of, read_file_base64
from deeparche.product.orch.config import (
    InputAttachmentConfig,
    load_config,
    resolve_input_attachments_config,
)
from deeparche.product.orch import paths as _paths

__all__ = [
    "CleanupInfo",
    "InputAttachmentError",
    "InputAttachmentRef",
    "InputAttachmentService",
    "InputStorageInfo",
    "TurnInput",
]

META_FILENAME = ".input-attachment.json"
LOCK_FILENAME = ".input-attachment.lock"
META_SCHEMA = 1
CHUNK_SIZE = 1024 * 1024
LOCK_TIMEOUT_S = 2.0
MAX_SAFE_NAME_CHARS = 120
MAX_DISPLAY_NAME_CHARS = 255

#: 路径分量（session_id / attachment_id）只接受内部生成的 ASCII 形状。
_COMPONENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)


class InputAttachmentError(ValueError):
    """输入附件领域错误（稳定 `code`；harness 服务面映射为 HarnessError）。"""

    code = "invalid_attachment"

    def __init__(self, message: str, *, code: str = "") -> None:
        self.code = str(code or self.code or "invalid_attachment")
        super().__init__(str(message))


@dataclass(frozen=True)
class InputAttachmentRef:
    """附件身份（输入真源；路径块只是渲染结果，不反向解析）。"""

    attachment_id: str
    session_id: str
    display_name: str
    media_type: str
    size_bytes: int
    sha256: str
    workspace_relative_path: str
    status: str
    created_at: str


@dataclass(frozen=True)
class InputStorageInfo:
    """会话附件存储统计（只读；`bound`/`unbound` 是附件数）。"""

    session_id: str
    files: int = 0
    bytes: int = 0
    bound: int = 0
    unbound: int = 0


@dataclass(frozen=True)
class CleanupInfo:
    """清理结果（`dry_run=True` 只返回候选，不删除）。"""

    session_id: str
    scope: str
    dry_run: bool
    candidates: tuple[InputAttachmentRef, ...] = ()
    deleted: int = 0
    bytes_reclaimed: int = 0
    skipped_bound: int = 0


@dataclass(frozen=True)
class TurnInput:
    """一个回合的结构化输入（`model_text` 与媒体块只生成这一次）。"""

    text: str
    attachments: tuple[InputAttachmentRef, ...] = ()
    model_text: str = ""
    media_parts: tuple[Any, ...] = ()


def _utc_now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _format_size(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    value = float(size)
    for unit in ("KiB", "MiB", "GiB", "TiB"):
        value /= 1024.0
        if value < 1024.0 or unit == "TiB":
            return f"{value:.1f} {unit}"
    return f"{size} B"


def _is_reparse(st: os.stat_result) -> bool:
    attributes = int(getattr(st, "st_file_attributes", 0) or 0)
    return bool(attributes & _REPARSE_POINT)


def _assert_plain_dir(path: Path, *, label: str) -> None:
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise InputAttachmentError(
            f"{label} 不可读：{path}: {exc}",
            code="attachment_storage_error") from exc
    if stat.S_ISLNK(st.st_mode) or _is_reparse(st) or not stat.S_ISDIR(st.st_mode):
        raise InputAttachmentError(
            f"{label} 必须是非 symlink 目录：{path}", code="invalid_attachment")


def _assert_plain_file(path: Path, *, label: str) -> None:
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise InputAttachmentError(
            f"{label} 不存在或不可读：{path}: {exc}",
            code="attachment_storage_error") from exc
    if stat.S_ISLNK(st.st_mode) or _is_reparse(st) or not stat.S_ISREG(st.st_mode):
        raise InputAttachmentError(
            f"{label} 必须是普通文件（禁止 symlink）：{path}",
            code="invalid_attachment")


def _is_within(path: str, root: str) -> bool:
    try:
        return os.path.commonpath([path, root]) == root
    except ValueError:
        return False


def _component(value: Any, label: str) -> str:
    text = str(value or "").strip()
    if (not text or text in (".", "..") or len(text) > 128
            or not _COMPONENT_RE.fullmatch(text)):
        raise InputAttachmentError(
            f"{label} 不是合法路径分量：{value!r}", code="invalid_attachment")
    return text


def _clean_display_name(filename: Any) -> str:
    raw = str(filename or "").strip()
    if (not raw or raw in (".", "..") or len(raw) > MAX_DISPLAY_NAME_CHARS
            or "/" in raw or "\\" in raw or "\x00" in raw):
        raise InputAttachmentError(
            f"filename 必须是纯文件名（禁止路径分隔）：{filename!r}",
            code="invalid_attachment")
    cleaned = "".join("_" if ord(ch) < 32 else ch for ch in raw).strip()
    if not cleaned or cleaned in (".", ".."):
        raise InputAttachmentError(
            f"filename 清理后为空：{filename!r}", code="invalid_attachment")
    return cleaned


def _safe_name(display_name: str) -> str:
    """展示名 → 落盘名（Windows/POSIX 共用安全子集；不覆盖、不留隐藏名）。"""
    name = display_name.strip()
    for bad in '<>:"/\\|?*':
        name = name.replace(bad, "_")
    name = "".join("_" if ord(ch) < 32 else ch for ch in name)
    name = name.strip(" .").lstrip(".")
    if not name:
        name = "attachment"
    stem, ext = os.path.splitext(name)
    if stem.split(".")[0].upper() in _WINDOWS_RESERVED:
        stem = f"_{stem}"
    if not stem:
        stem = "attachment"
    name = f"{stem}{ext}"
    if len(name) > MAX_SAFE_NAME_CHARS:
        keep = max(1, MAX_SAFE_NAME_CHARS - len(ext))
        name = f"{stem[:keep]}{ext}"
    if name in (META_FILENAME, LOCK_FILENAME) or name.startswith(".part-"):
        name = f"_{name}"
    return name


def _safe_meta_name(meta: dict) -> str:
    name = str(meta.get("safe_name") or "")
    if (not name or name.startswith(".") or "/" in name or "\\" in name
            or "\x00" in name):
        raise InputAttachmentError(
            f"附件元数据 safe_name 非法：{name!r}", code="invalid_attachment")
    return name


def _atomic_write_json(path: Path, payload: dict) -> None:
    tmp = path.with_name(f".{path.name}.tmp-{uuid.uuid4().hex}")
    data = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                      indent=2).encode("utf-8")
    fd = -1
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                     | getattr(os, "O_BINARY", 0), 0o600)
        with os.fdopen(fd, "wb") as fh:
            fd = -1
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        replace_with_retry(tmp, path)
    except OSError as exc:
        raise InputAttachmentError(
            f"附件元数据写入失败：{path}: {exc}",
            code="attachment_storage_error") from exc
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def _remove_tree(path: Path) -> None:
    for root, dirs, files in os.walk(path, topdown=False):
        for name in files:
            try:
                os.unlink(os.path.join(root, name))
            except OSError:
                pass
        for name in dirs:
            try:
                os.rmdir(os.path.join(root, name))
            except OSError:
                pass
    try:
        path.rmdir()
    except OSError:
        pass


def _iter_content(content: Any) -> Iterator[bytes]:
    if isinstance(content, (bytes, bytearray, memoryview)):
        view = memoryview(content)
        for start in range(0, len(view), CHUNK_SIZE):
            yield bytes(view[start:start + CHUNK_SIZE])
        return
    reader = getattr(content, "read", None)
    if not callable(reader):
        raise InputAttachmentError(
            "content 必须是 bytes-like 或二进制文件对象",
            code="invalid_attachment")
    while True:
        chunk = reader(CHUNK_SIZE)
        if chunk is None:
            return
        if isinstance(chunk, str):
            raise InputAttachmentError(
                "content 必须是二进制；收到文本流", code="invalid_attachment")
        if not isinstance(chunk, (bytes, bytearray, memoryview)):
            raise InputAttachmentError(
                f"content.read 返回非法类型：{type(chunk).__name__}",
                code="invalid_attachment")
        if not chunk:
            return
        yield bytes(chunk)


def _write_stream(path: Path, content: Any, *,
                  limit: int | None, limit_label: str) -> tuple[int, str]:
    """流式写临时文件，返回 (size, sha256)；超限时清理半成品并可见报错。"""
    digest = hashlib.sha256()
    size = 0
    fd = -1
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                     | getattr(os, "O_BINARY", 0), 0o600)
        with os.fdopen(fd, "wb") as fh:
            fd = -1
            for chunk in _iter_content(content):
                if limit is not None and size + len(chunk) > limit:
                    raise InputAttachmentError(
                        f"{limit_label} 超限（已写 {size} 字节，上限 {limit}）",
                        code="attachment_limit_exceeded")
                fh.write(chunk)
                digest.update(chunk)
                size += len(chunk)
            fh.flush()
            os.fsync(fh.fileno())
    except OSError as exc:
        raise InputAttachmentError(
            f"附件写入失败：{path}: {exc}",
            code="attachment_storage_error") from exc
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return size, digest.hexdigest()


class InputAttachmentService:
    """会话级对话输入附件服务（单源：配置/路径/落盘/绑定/清理）。

    Args:
        work_dir: 工作区根（附件路径锚点）。
        toml_config: 显式配置（缺省从 `work_dir` 的配置来源 `load_config`）。
        config: 已解析配置（测试/嵌入注入；优先于 `toml_config`）。
    """

    def __init__(self, work_dir: str | Path, *,
                 toml_config: dict | None = None,
                 config: InputAttachmentConfig | None = None) -> None:
        self.work_dir = os.path.abspath(str(work_dir))
        if config is not None:
            self.config = config
        else:
            loaded = (load_config(self.work_dir)
                      if toml_config is None else toml_config)
            self.config = resolve_input_attachments_config(loaded)

    # ------------------------------------------------------------------
    # 公共 API
    # ------------------------------------------------------------------

    def attach(self, session_id: str, filename: str, media_type: str,
               content: Any) -> InputAttachmentRef:
        """流式落盘一个附件（safe_name / 原子写 / sha256 / 不覆盖）。"""
        if not self.config.enabled:
            raise InputAttachmentError(
                "[input.attachments].enabled=false，附件功能已关闭",
                code="input_attachments_disabled")
        sid = _component(session_id, "session_id")
        display = _clean_display_name(filename)
        mime = str(media_type or "").strip() or (mime_for_path(display) or "")
        ext = os.path.splitext(display)[1].lower()
        if self.config.allowed_exts and ext not in self.config.allowed_exts:
            raise InputAttachmentError(
                f"扩展名 {ext or '(无)'} 不在 allowed_exts 中",
                code="attachment_limit_exceeded")
        safe_name = _safe_name(display)
        with self._session_lock(sid) as sdir:
            if self.config.auto_cleanup and self.config.orphan_ttl_seconds > 0:
                self._auto_cleanup_locked(sdir, time.time())
            total = self._session_bytes_locked(sdir)
            per_file = int(self.config.max_bytes_per_file or 0)
            session_limit = int(self.config.max_bytes_per_session or 0)
            remaining = None
            if session_limit > 0:
                remaining = session_limit - total
                if remaining <= 0:
                    raise InputAttachmentError(
                        f"会话附件总量已达上限（{total}/{session_limit} 字节）",
                        code="attachment_limit_exceeded")
            if per_file > 0 and (remaining is None or per_file <= remaining):
                limit = per_file
                limit_label = "单文件上限"
            elif remaining is not None:
                limit = remaining
                limit_label = "会话附件总量上限"
            else:
                limit = None
                limit_label = "附件大小"
            attachment_id, adir = self._new_attachment_dir(sdir)
            tmp = adir / f".part-{uuid.uuid4().hex}"
            final = adir / safe_name
            try:
                size, sha256 = _write_stream(
                    tmp, content, limit=limit, limit_label=limit_label)
                if final.exists() or final.is_symlink():
                    raise InputAttachmentError(
                        f"附件目标已存在，禁止覆盖：{final}",
                        code="invalid_attachment")
                try:
                    os.rename(tmp, final)
                except OSError as exc:
                    raise InputAttachmentError(
                        f"附件落盘失败：{final}: {exc}",
                        code="attachment_storage_error") from exc
                _assert_plain_file(final, label="附件")
                relative = self._relative_path(final)
                created_at = _utc_now_iso()
                meta = {
                    "schema": META_SCHEMA,
                    "attachment_id": attachment_id,
                    "session_id": sid,
                    "work_dir": self.work_dir,
                    "display_name": display,
                    "media_type": mime,
                    "size_bytes": size,
                    "sha256": sha256,
                    "safe_name": safe_name,
                    "relative_path": relative,
                    "status": "ready",
                    "created_at": created_at,
                    "created_at_epoch": time.time(),
                    "bound_at": "",
                }
                _atomic_write_json(adir / META_FILENAME, meta)
            except BaseException:
                _remove_tree(adir)
                raise
            return self._ref(meta)

    def drop(self, session_id: str, attachment_id: str) -> bool:
        """删除 ready/unbound 附件；bound ⇒ `attachment_already_bound`。"""
        sid = _component(session_id, "session_id")
        aid = _component(attachment_id, "attachment_id")
        with self._session_lock(sid) as sdir:
            adir = self._attachment_dir(sdir, aid)
            meta = self._read_meta(adir)
            if meta is None:
                raise InputAttachmentError(
                    f"附件不存在：{attachment_id!r}", code="attachment_not_found")
            if meta.get("status") == "bound":
                raise InputAttachmentError(
                    f"附件已绑定到用户回合，禁止删除：{attachment_id!r}",
                    code="attachment_already_bound")
            _remove_tree(adir)
            return True

    def storage(self, session_id: str) -> InputStorageInfo:
        """只读统计（不创建 session 目录；不跟随 symlink）。"""
        sid = _component(session_id, "session_id")
        sdir = self._existing_uploads_dir(sid)
        if sdir is None:
            return InputStorageInfo(session_id=sid)
        _assert_plain_dir(sdir, label="附件 session 目录")
        files = 0
        total = 0
        bound = 0
        unbound = 0
        for meta, adir in self._scan_metas(sdir):
            status = str(meta.get("status") or "")
            if status == "bound":
                bound += 1
            else:
                unbound += 1
            try:
                payload = adir / _safe_meta_name(meta)
                if payload.is_file() and not payload.is_symlink():
                    st = os.lstat(payload)
                    files += 1
                    total += int(st.st_size)
            except (OSError, InputAttachmentError):
                continue
        return InputStorageInfo(
            session_id=sid, files=files, bytes=total,
            bound=bound, unbound=unbound)

    def cleanup(self, session_id: str, *, scope: str = "unbound",
                older_than: float | int | None = None,
                dry_run: bool = True,
                confirm: bool = False) -> CleanupInfo:
        """显式清理未绑定附件；默认 dry_run；`confirm=True` 才删除。"""
        sid = _component(session_id, "session_id")
        scope_text = str(scope or "unbound").strip()
        if scope_text != "unbound":
            raise InputAttachmentError(
                f"cleanup 只支持 scope='unbound'，收到 {scope!r}",
                code="invalid_argument")
        age = None
        if older_than is not None:
            if (isinstance(older_than, bool)
                    or not isinstance(older_than, (int, float))
                    or older_than < 0):
                raise InputAttachmentError(
                    "older_than 必须是非负秒数", code="invalid_argument")
            age = float(older_than)
        with self._session_lock(sid) as sdir:
            now = time.time()
            candidates: list[tuple[dict, Path]] = []
            skipped_bound = 0
            for meta, adir in self._scan_metas(sdir):
                if str(meta.get("status") or "") == "bound":
                    skipped_bound += 1
                    continue
                if age is not None:
                    created = float(meta.get("created_at_epoch") or 0.0)
                    if now - created < age:
                        continue
                candidates.append((meta, adir))
            refs = tuple(self._ref(meta) for meta, _adir in candidates)
            if dry_run:
                return CleanupInfo(
                    session_id=sid, scope=scope_text, dry_run=True,
                    candidates=refs, skipped_bound=skipped_bound)
            if not confirm:
                raise InputAttachmentError(
                    "执行清理需要 confirm=True（默认 dry_run）",
                    code="cleanup_confirmation_required")
            deleted = 0
            reclaimed = 0
            failed: list[str] = []
            for meta, adir in candidates:
                size = int(meta.get("size_bytes") or 0)
                before = adir.exists()
                _remove_tree(adir)
                if before and not adir.exists():
                    deleted += 1
                    reclaimed += size
                else:
                    failed.append(str(adir))
            if failed:
                raise InputAttachmentError(
                    f"有 {len(failed)} 个附件目录未能删除：{failed[:3]}",
                    code="attachment_storage_error")
            return CleanupInfo(
                session_id=sid, scope=scope_text, dry_run=False,
                candidates=refs, deleted=deleted,
                bytes_reclaimed=reclaimed, skipped_bound=skipped_bound)

    # ------------------------------------------------------------------
    # 回合绑定（一次绑定；失败回滚仅用于「入队被拒」）
    # ------------------------------------------------------------------

    def start_turn(self, session_id: str, text: str,
                   attachment_ids: Iterable[str], *,
                   extra_media_parts: Iterable[Any] | None = None,
                   capabilities: dict | None = None,
                   attachment_media: str = "path") -> TurnInput:
        """校验 + 渲染 + 绑定一次；返回有序 TurnInput（模型块只生成一次）。

        `attachment_media`（DEC-000128）：`path`（默认）只为所有附件生成
        文本路径块；`auto` 额外按 `capabilities` 的 modalities 生成媒体块。
        """
        if not self.config.enabled:
            raise InputAttachmentError(
                "[input.attachments].enabled=false，附件功能已关闭",
                code="input_attachments_disabled")
        media_mode = str(attachment_media or "path").strip().lower()
        if media_mode not in ("path", "auto"):
            raise InputAttachmentError(
                f"attachment_media 只允许 path/auto，收到 {attachment_media!r}",
                code="invalid_argument")
        sid = _component(session_id, "session_id")
        ids = [str(item or "").strip() for item in (attachment_ids or ())]
        text = str(text or "")
        extras = tuple(extra_media_parts or ())
        if not ids:
            return TurnInput(text=text, model_text=text, media_parts=extras)
        if len(set(ids)) != len(ids):
            raise InputAttachmentError(
                "attachments 中存在重复 attachment_id", code="invalid_argument")
        limit = int(self.config.max_files_per_turn or 0)
        if limit > 0 and len(ids) > limit:
            raise InputAttachmentError(
                f"单个回合附件数超限（{len(ids)} > {limit}）",
                code="attachment_limit_exceeded")
        with self._session_lock(sid) as sdir:
            rows: list[tuple[dict, Path, Path]] = []
            for raw_id in ids:
                aid = _component(raw_id, "attachment_id")
                adir = self._attachment_dir(sdir, aid)
                meta = self._read_meta(adir)
                if meta is None:
                    raise InputAttachmentError(
                        f"附件不存在：{raw_id!r}", code="attachment_not_found")
                if str(meta.get("session_id") or "") != sid:
                    raise InputAttachmentError(
                        f"附件不属于当前会话：{raw_id!r}",
                        code="attachment_not_found")
                if str(meta.get("status") or "") == "bound":
                    raise InputAttachmentError(
                        f"附件已绑定到用户回合：{raw_id!r}",
                        code="attachment_already_bound")
                if str(meta.get("status") or "") != "ready":
                    raise InputAttachmentError(
                        f"附件状态不可用：{raw_id!r}", code="invalid_attachment")
                payload = adir / _safe_meta_name(meta)
                _assert_plain_file(payload, label="附件")
                rows.append((meta, adir, payload))
            refs = tuple(self._ref(meta) for meta, _adir, _payload in rows)
            model_text = self._render_model_text(text, refs)
            parts = (list(self._media_parts(rows, capabilities))
                     if media_mode == "auto" else [])
            parts.extend(extras)
            bound_at = _utc_now_iso()
            updated: list[tuple[Path, dict]] = []
            try:
                for meta, adir, _payload in rows:
                    new_meta = dict(meta)
                    new_meta["status"] = "bound"
                    new_meta["bound_at"] = bound_at
                    _atomic_write_json(adir / META_FILENAME, new_meta)
                    updated.append((adir, meta))
            except BaseException:
                for adir, old in updated:
                    try:
                        _atomic_write_json(adir / META_FILENAME, old)
                    except Exception:                     # noqa: BLE001
                        pass
                raise
            bound_refs = tuple(
                replace(ref, status="bound") for ref in refs)
            return TurnInput(
                text=text, attachments=bound_refs,
                model_text=model_text, media_parts=tuple(parts))

    def rollback_turn(self, session_id: str,
                      attachment_ids: Iterable[str]) -> None:
        """`turn.submit/stream` 入队被拒时回滚本次绑定（仅 ready 回滚）。"""
        sid = _component(session_id, "session_id")
        ids = [str(item or "").strip() for item in (attachment_ids or ())]
        if not ids:
            return
        try:
            with self._session_lock(sid) as sdir:
                for raw_id in ids:
                    try:
                        adir = self._attachment_dir(
                            sdir, _component(raw_id, "attachment_id"))
                    except InputAttachmentError:
                        continue
                    meta = self._read_meta(adir)
                    if meta is None or meta.get("status") != "bound":
                        continue
                    updated = dict(meta)
                    updated["status"] = "ready"
                    updated["bound_at"] = ""
                    try:
                        _atomic_write_json(adir / META_FILENAME, updated)
                    except InputAttachmentError as exc:
                        warnings.warn(
                            f"[input-attachment] 回滚绑定失败：{adir}: {exc}",
                            RuntimeWarning)
        except InputAttachmentError as exc:
            warnings.warn(
                f"[input-attachment] 回滚绑定失败：{exc}", RuntimeWarning)

    # ------------------------------------------------------------------
    # 渲染（不做文本反向解析）
    # ------------------------------------------------------------------

    def _render_model_text(self, text: str,
                           refs: tuple[InputAttachmentRef, ...]) -> str:
        """所有附件默认生成文本路径块（DEC-000128——不按 modality 跳过）。"""
        blocks: list[str] = []
        for index, ref in enumerate(refs, 1):
            blocks.append("\n".join((
                f"[上传附件 {index}]",
                f"显示名：{ref.display_name}",
                f"类型：{ref.media_type or '未知'}",
                f"大小：{_format_size(ref.size_bytes)}",
                f"路径：{ref.workspace_relative_path}",
            )))
        if not blocks:
            return text
        rendered = "\n\n".join(blocks)
        return f"{text}\n\n{rendered}" if text else rendered

    def _media_parts(self, rows: list[tuple[dict, Path, Path]],
                     capabilities: dict | None) -> list[Any]:
        """`auto` 模式：只对当前模型支持的 modality 编码媒体块。

        不支持的 modality 不加 Part（路径块已在 `model_text`）——不伪造
        可发送的 base64 媒体；同一编码单源 `read_file_base64`。
        """
        from deeparche.core.types import Part

        modalities = set((capabilities or {}).get("modalities") or ())
        parts: list[Any] = []
        for meta, _adir, payload in rows:
            mime = str(meta.get("media_type") or "")
            modality = modality_of(mime)
            if not modality or modality not in modalities:
                continue
            abs_path = str(payload)
            try:
                encoded = read_file_base64(abs_path)
            except OSError as exc:
                raise InputAttachmentError(
                    f"附件读取失败：{payload}: {exc}",
                    code="attachment_storage_error") from exc
            parts.append(Part(
                type="media", media_base64=encoded,
                media_path=abs_path, mime_type=mime))
        return parts

    # ------------------------------------------------------------------
    # 路径 / 元数据 / 扫描
    # ------------------------------------------------------------------

    @contextmanager
    def _session_lock(self, session_id: str) -> Iterator[Path]:
        sdir = self._ensure_session_dir(session_id)
        lock_path = sdir / LOCK_FILENAME
        if lock_path.is_symlink():
            raise InputAttachmentError(
                f"附件锁文件禁止 symlink：{lock_path}",
                code="invalid_attachment")
        if lock_path.exists():
            try:
                st = os.lstat(lock_path)
            except OSError as exc:
                raise InputAttachmentError(
                    f"附件锁文件不可用：{lock_path}: {exc}",
                    code="attachment_storage_error") from exc
            if _is_reparse(st) or not stat.S_ISREG(st.st_mode):
                raise InputAttachmentError(
                    f"附件锁文件必须是普通文件：{lock_path}",
                    code="invalid_attachment")
        try:
            with FileLock(lock_path, timeout=LOCK_TIMEOUT_S):
                yield sdir
        except FileLockError as exc:
            raise InputAttachmentError(
                f"附件锁失败：{sdir}: {exc}",
                code="attachment_storage_error") from exc

    def _ensure_child_plain(self, parent: Path, child: Path,
                            label: str) -> None:
        try:
            child.mkdir()
        except FileExistsError:
            pass
        except OSError as exc:
            raise InputAttachmentError(
                f"{label}创建失败：{child}: {exc}",
                code="attachment_storage_error") from exc
        _assert_plain_dir(child, label=label)
        if not _is_within(os.path.realpath(child), os.path.realpath(parent)):
            raise InputAttachmentError(
                f"{label}越界：{child}", code="invalid_attachment")

    def _existing_uploads_dir(self, session_id: str) -> Path | None:
        """只读解析会话内 uploads 目录；任一级不存在返回 None（不建目录）。"""
        work = Path(self.work_dir)
        local_root = work / _paths.LOCAL_DIR
        sessions_root = _paths.sessions_dir(self.work_dir)
        session_dir = sessions_root / session_id
        attachments = session_dir / _paths.ATTACHMENTS_DIRNAME
        uploads = attachments / _paths.UPLOADS_DIRNAME
        for parent, child, label in (
                (work, local_root, "本地状态目录"),
                (local_root, sessions_root, "会话根目录"),
                (sessions_root, session_dir, "会话目录"),
                (session_dir, attachments, "会话附件目录"),
                (attachments, uploads, "附件 session 目录")):
            if not child.exists() and not child.is_symlink():
                return None
            _assert_plain_dir(child, label=label)
            if not _is_within(os.path.realpath(child),
                              os.path.realpath(parent)):
                raise InputAttachmentError(
                    f"{label}越界：{child}", code="invalid_attachment")
        return uploads

    def _ensure_session_dir(self, session_id: str) -> Path:
        uploads = _paths.session_uploads_dir(self.work_dir, session_id)
        attachments = uploads.parent
        session_dir = attachments.parent
        sessions_root = session_dir.parent
        local_root = sessions_root.parent
        self._ensure_child_plain(Path(self.work_dir), local_root,
                                 "本地状态目录")
        self._ensure_child_plain(local_root, sessions_root, "会话根目录")
        self._ensure_child_plain(sessions_root, session_dir, "会话目录")
        self._ensure_child_plain(session_dir, attachments, "会话附件目录")
        self._ensure_child_plain(attachments, uploads, "附件 session 目录")
        return uploads

    def _new_attachment_dir(self, sdir: Path) -> tuple[str, Path]:
        for _ in range(8):
            attachment_id = f"att-{uuid.uuid4().hex}"
            adir = sdir / attachment_id
            try:
                adir.mkdir()
            except FileExistsError:
                continue
            except OSError as exc:
                raise InputAttachmentError(
                    f"附件目录创建失败：{adir}: {exc}",
                    code="attachment_storage_error") from exc
            _assert_plain_dir(adir, label="附件目录")
            if not _is_within(os.path.realpath(adir), os.path.realpath(sdir)):
                raise InputAttachmentError(
                    f"附件目录越界：{adir}", code="invalid_attachment")
            return attachment_id, adir
        raise InputAttachmentError(
            "无法分配附件目录（连续冲突）", code="attachment_storage_error")

    def _attachment_dir(self, sdir: Path, attachment_id: str) -> Path:
        adir = sdir / attachment_id
        if not adir.exists():
            raise InputAttachmentError(
                f"附件不存在：{attachment_id!r}",
                code="attachment_not_found")
        _assert_plain_dir(adir, label="附件目录")
        if not _is_within(os.path.realpath(adir), os.path.realpath(sdir)):
            raise InputAttachmentError(
                f"附件目录越界：{adir}", code="invalid_attachment")
        return adir

    def _read_meta(self, adir: Path) -> dict | None:
        meta_path = adir / META_FILENAME
        try:
            if not meta_path.is_file() or meta_path.is_symlink():
                return None
            raw = meta_path.read_text(encoding="utf-8")
            meta = json.loads(raw)
        except (OSError, ValueError):
            return None
        if not isinstance(meta, dict) or int(meta.get("schema") or 0) != META_SCHEMA:
            return None
        if str(meta.get("attachment_id") or "") != adir.name:
            return None
        if str(meta.get("status") or "") not in ("ready", "bound"):
            return None
        return meta

    def _scan_metas(self, sdir: Path) -> Iterator[tuple[dict, Path]]:
        try:
            entries = list(os.scandir(sdir))
        except OSError as exc:
            raise InputAttachmentError(
                f"附件目录不可读：{sdir}: {exc}",
                code="attachment_storage_error") from exc
        for entry in entries:
            if entry.name in (LOCK_FILENAME, META_FILENAME):
                continue
            try:
                if not entry.is_dir(follow_symlinks=False):
                    continue
                adir = Path(entry.path)
                _assert_plain_dir(adir, label="附件目录")
            except (OSError, InputAttachmentError):
                continue
            meta = self._read_meta(adir)
            if meta is not None:
                yield meta, adir

    def _session_bytes_locked(self, sdir: Path) -> int:
        total = 0
        for meta, adir in self._scan_metas(sdir):
            try:
                payload = adir / _safe_meta_name(meta)
                if payload.is_file() and not payload.is_symlink():
                    total += int(os.lstat(payload).st_size)
            except (OSError, InputAttachmentError):
                continue
        return total

    def _auto_cleanup_locked(self, sdir: Path, now: float) -> None:
        ttl = int(self.config.orphan_ttl_seconds or 0)
        if ttl <= 0:
            return
        for meta, adir in list(self._scan_metas(sdir)):
            if str(meta.get("status") or "") != "ready":
                continue
            created = float(meta.get("created_at_epoch") or 0.0)
            if now - created < ttl:
                continue
            try:
                _remove_tree(adir)
            except Exception as exc:                     # noqa: BLE001
                warnings.warn(
                    f"[input-attachment] 自动清理失败：{adir}: {exc}",
                    RuntimeWarning)

    def _relative_path(self, payload: Path) -> str:
        rel = os.path.relpath(str(payload), self.work_dir)
        rel = rel.replace(os.sep, "/")
        if rel == ".." or rel.startswith("../") or os.path.isabs(rel):
            raise InputAttachmentError(
                f"附件路径越出工作区：{payload}", code="invalid_attachment")
        return rel

    def _ref(self, meta: dict) -> InputAttachmentRef:
        return InputAttachmentRef(
            attachment_id=str(meta.get("attachment_id") or ""),
            session_id=str(meta.get("session_id") or ""),
            display_name=str(meta.get("display_name") or ""),
            media_type=str(meta.get("media_type") or ""),
            size_bytes=int(meta.get("size_bytes") or 0),
            sha256=str(meta.get("sha256") or ""),
            workspace_relative_path=str(meta.get("relative_path") or ""),
            status=str(meta.get("status") or ""),
            created_at=str(meta.get("created_at") or ""),
        )
