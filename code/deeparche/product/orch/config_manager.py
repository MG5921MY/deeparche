"""统一配置管理器（2026-09-30 新建 —— 目标 ③ 内核切片）。

用户诉求：「有关审批模式变更应当存在对 toml 文件的修改（我们需要新增统一配置 和
增删改查，管理器（deeparche.toml、权限 toml、工具 toml、agents.toml 等诸如此类的
统一管理器 为我们后续新增 cli 或者 webui 等 展示层 设置能力做准备）保证能力来源
一致，路径一致、语义一致，需要避免损坏，错误复写，错误删除配置文件信息或者注释，
同时提供备份功能，每次修改将原有配置 按照 备份到
配置目录 config_backup/类型/name.toml(这里是配置后缀toml是参考).bak.yyyy-mm-dd-hh-mm-ss
进行统一备份 避免配置文件损坏」。

设计（与既有层的关系）：
- **写盘底座** = `product/orch/config_write.py`（唯一 TOML 写入口，行级手术保注释）；
  本模块**不重造写入**，只在其上加：**改前备份**、**键路径 CRUD**、**回读校验**、
  **恢复**——即"展示层（CLI/WebUI）设置能力"的统一入口。
- 路径：目标文件由调用方给出（`deeparche.toml` 三级 / `permissions.toml` /
  工具配置 / `agents.toml` 均可），本模块不猜路径（**路径单一**由各自 builder 保证）。
- 备份：`<目标同级或指定根>/config_backup/<类型>/<name>.<后缀>.bak.YYYY-MM-DD-HH-mm-ss`
  （类型默认取文件名 stem；后缀保留原后缀，便于同目录多格式共存）。
  ⚠️ **仅当原文件存在**时备份（新文件无内容可备）——返回 `None` 表示"无需备份"。
- 语义：`set` = 追加或就地替换该键；`get` 缺失 → `None`；`unset` = **只删该键行**
  （保留同节其它键/注释/顺序）；非法 TOML → 写前拒绝（`ConfigWriteError` 冒泡）。

纪律：零新 pip（tomllib/tomli 既有）；不静默（每次失败都抛可见异常或返回原因）。
"""

from __future__ import annotations

import heapq
import math
import os
import re
import shutil
import warnings
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from deeparche.product.orch.config_write import (
    ConfigWriteError,
    atomic_write_text,
    upsert_toml_keys,
)

__all__ = [
    "ConfigManager",
    "EnvRefConflict",
    "EnvRefWriteResult",
    "backup_path",
    "split_key_path",
    "CONFIG_BACKUPS_DEFAULT_LIMIT",
    "CONFIG_BACKUPS_MAX_LIMIT",
    "validate_backups_limit",
]

CONFIG_BACKUPS_DEFAULT_LIMIT = 50
CONFIG_BACKUPS_MAX_LIMIT = 500


def validate_backups_limit(limit: Any) -> int:
    """备份页 limit 校验（正整数 + 硬上限；limit<=0/非法类型拒绝）。"""
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError(f"limit 必须是正整数：{limit!r}")
    if limit > CONFIG_BACKUPS_MAX_LIMIT:
        raise ValueError(
            f"limit 不能超过 {CONFIG_BACKUPS_MAX_LIMIT}：{limit}")
    return int(limit)


def split_key_path(key_path: str) -> tuple[str, str]:
    """`"a.b.c"` → `("a.b", "c")`（节路径 + 键名）；无点 → `("", key)`。"""
    parts = [p for p in str(key_path or "").split(".") if p]
    if not parts:
        raise ValueError("键路径为空")
    if len(parts) == 1:
        return "", parts[0]
    return ".".join(parts[:-1]), parts[-1]


def backup_path(target: str | os.PathLike[str], *,
                kind: str | None = None, root: str | os.PathLike[str] | None = None,
                now: datetime | None = None) -> Path:
    """备份目标路径（**命名严格按用户要求**）。

    `.../config_backup/<类型>/<name>.<后缀>.bak.YYYY-MM-DD-HH-mm-ss`
    - 类型默认 = 文件 stem（如 `deeparche` / `permissions`）；
    - 根默认 = 目标文件所在目录；可用 `root` 指定（如 `<work_dir>/config_backup`）。
    """
    p = Path(target)
    kind_name = str(kind or p.stem)
    base = Path(root) if root else (p.parent / "config_backup")
    # 备份戳用**本机本地时间**（与用户给定命名一致；有意 naive）
    stamp = (now or datetime.now()).strftime("%Y-%m-%d-%H-%M-%S")  # noqa: DTZ005
    name = f"{p.stem}.{p.suffix.lstrip('.') or 'toml'}.bak.{stamp}"
    return base / kind_name / name


_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_ENV_REF_RE = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)\}$")


@dataclass(frozen=True)
class EnvRefConflict:
    """env-ref 写入冲突/失败的结构化描述（不含 secret 值）。"""

    code: str
    message: str
    env_key: str = ""
    env_path: str = ""
    config_path: str = ""
    key_path: str = ""
    existing_kind: str = ""
    previous_ref: str | None = None
    shared_refs: tuple[str, ...] = ()
    retry_hints: tuple[str, ...] = ()


@dataclass(frozen=True)
class EnvRefWriteResult:
    """`ConfigManager.set_env_ref` 的结构化结果（不含 secret 值）。"""

    ok: bool
    changed: bool
    key_path: str
    env_key: str
    env_path: str
    config_path: str
    config_ref: str = ""
    previous_ref: str | None = None
    shared_refs: tuple[str, ...] = ()
    process_env_present: bool = False
    backup_env: str | None = None
    backup_config: str | None = None
    verified: bool = False
    conflict: EnvRefConflict | None = None


def _env_ref_of(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    m = _ENV_REF_RE.fullmatch(value.strip())
    return m.group(1) if m else None


def _iter_config_refs(node: object, path: str = ""):
    if isinstance(node, dict):
        for key, val in node.items():
            child = f"{path}.{key}" if path else str(key)
            yield from _iter_config_refs(val, child)
    elif isinstance(node, list):
        for i, val in enumerate(node):
            yield from _iter_config_refs(val, f"{path}[{i}]")
    elif isinstance(node, str):
        ref = _env_ref_of(node)
        if ref is not None:
            yield path, ref


def _shared_refs(data: dict, env_key: str, *, exclude_path: str) -> tuple[str, ...]:
    return tuple(sorted(
        path for path, ref in _iter_config_refs(data)
        if ref == env_key and path != exclude_path))


def _snapshot_file(path: Path) -> bytes | None:
    return path.read_bytes() if path.is_file() else None


def _restore_file(path: Path, before: bytes | None, *, new_mode: int) -> None:
    if before is None:
        path.unlink(missing_ok=True)
        return
    atomic_write_text(path, before.decode("utf-8"), new_mode=new_mode,
                      preserve_mode=True)


def _env_backup_path(env_path: Path, *, root: Path | None = None,
                     now: datetime | None = None) -> Path:
    base = Path(root) if root else (env_path.parent / "config_backup")
    stamp = (now or datetime.now()).strftime("%Y-%m-%d-%H-%M-%S")  # noqa: DTZ005
    return base / "env" / f"env.bak.{stamp}"


def _backup_env_file(env_path: Path, *, root: Path | None = None,
                     now: datetime | None = None) -> Path | None:
    if not env_path.is_file():
        return None
    dst = _env_backup_path(env_path, root=root, now=now)
    dst.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        for directory in dict.fromkeys((dst.parent.parent, dst.parent)):
            try:
                os.chmod(directory, 0o700)
            except OSError as exc:
                warnings.warn(
                    f"备份目录无法设为 0700: {directory}: {exc}",
                    RuntimeWarning)
    if dst.exists():
        i = 1
        while True:
            cand = dst.with_name(f"{dst.name}-{i}")
            if not cand.exists():
                dst = cand
                break
            i += 1
    shutil.copy2(env_path, dst)
    return dst


def _read_env_entries_strict(env_path: Path):
    from deeparche.product.orch.env import parse_env_entries
    if not env_path.is_file():
        return [], {}, set()
    text = env_path.read_text(encoding="utf-8")
    entries = parse_env_entries(text)
    values: dict[str, str] = {}
    dups: set[str] = set()
    for key, value in entries:
        if key in values:
            dups.add(key)
        values[key] = value
    return entries, values, dups


class ConfigManager:
    """单一配置文件的增删改查 + 改前备份 + 回读校验（展示层设置能力的统一入口）。"""

    def __init__(self, target: str | os.PathLike[str], *,
                 kind: str | None = None,
                 backup_root: str | os.PathLike[str] | None = None,
                 keep_backups: bool = True,
                 new_mode: int = 0o644,
                 preserve_mode: bool = True) -> None:
        self.path = Path(target)
        self.kind = str(kind or self.path.stem)
        self.backup_root = backup_root
        self.keep_backups = bool(keep_backups)
        self.new_mode = new_mode
        self.preserve_mode = bool(preserve_mode)

    # ------------------------------------------------------------------ 读
    def load(self) -> dict:
        """读全文（缺失 → `{}`；非法 → 抛）。"""
        if not self.path.is_file():
            return {}
        import tomllib
        raw = self.path.read_text(encoding="utf-8").replace("\r\n", "\n")
        return tomllib.loads(raw) if raw.strip() else {}

    def get(self, key_path: str, default: Any = None) -> Any:
        section, key = split_key_path(key_path)
        cur: Any = self.load()
        for part in ([p for p in section.split(".") if p] if section else []):
            if not isinstance(cur, dict) or part not in cur:
                return default
            cur = cur[part]
        return cur.get(key, default) if isinstance(cur, dict) else default

    def keys(self, section: str = "") -> list[str]:
        cur: Any = self.load()
        for part in ([p for p in section.split(".") if p] if section else []):
            if not isinstance(cur, dict) or part not in cur:
                return []
            cur = cur[part]
        return sorted(cur) if isinstance(cur, dict) else []

    # ------------------------------------------------------------ 备份/恢复
    def backup(self, *, now: datetime | None = None) -> Path | None:
        """改前备份（原文件不存在 → `None`，不产生空备份）。

        **TOML-only**：不备份/不触碰 `.env`（env-ref 事务备份由
        `set_env_ref` 的 `.env` snapshot 负责）。
        """
        if not self.path.is_file() or not self.keep_backups:
            return None
        dst = backup_path(self.path, kind=self.kind, root=self.backup_root, now=now)
        dst.parent.mkdir(parents=True, exist_ok=True)
        if os.name == "posix":
            # 同时收紧 config_backup 根与类型子目录；best-effort，失败可见但不阻断。
            for directory in dict.fromkeys((dst.parent.parent, dst.parent)):
                try:
                    os.chmod(directory, 0o700)
                except OSError as exc:
                    warnings.warn(
                        f"备份目录无法设为 0700: {directory}: {exc}",
                        RuntimeWarning)
        # **绝不覆盖已有备份**（2026-09-30 实测缺陷：同一秒内两次备份 → 同路径 →
        # 把"要恢复的源备份"覆盖掉 → restore 失效。正是用户警告的"错误复写"）。
        # 同秒冲突时追加 `-N`（保留规范前缀，不改变常态命名）。
        if dst.exists():
            i = 1
            while True:
                cand = dst.with_name(f"{dst.name}-{i}")
                if not cand.exists():
                    dst = cand
                    break
                i += 1
        shutil.copy2(self.path, dst)
        return dst

    def restore(self, backup_file: str | os.PathLike[str]) -> dict:
        """从备份恢复（**只允许备份目录直接文件**；校验 TOML + 恢复前备份）。

        **TOML-only**：只恢复 TOML，不恢复/不触碰 `.env`（不保证跨文件同步）。

        2026-11-07 OUT-000151：
        - 路径 allowlist：拒绝 ../、绝对路径逃逸、子目录、symlink 解析后逃逸；
        - 读取 payload 后先 `tomllib` 校验；非法内容在备份/写入前失败；
        - 写入后 `load()` 回读，必须与 parsed 一致；否则 `ConfigWriteError`。
        """
        import tomllib

        allowed_dir = backup_path(
            self.path, kind=self.kind, root=self.backup_root).parent
        src = Path(backup_file).resolve(strict=True)
        allowed = allowed_dir.resolve(strict=False)
        if os.path.normcase(str(src.parent)) != os.path.normcase(str(allowed)):
            raise ValueError(
                f"备份必须是 {allowed} 下的直接文件: {backup_file!r}")

        # **先把源内容读进内存**——否则"恢复前备份"可能与 src 同路径而被覆盖（见上）
        # 读取用 bytes + UTF-8 解码，保留原文换行（`read_text()` 通用换行会把
        # CRLF 归一成 LF，写回丢失原换行风格/字节）。
        payload = src.read_bytes().decode("utf-8")
        try:
            parsed = tomllib.loads(payload.replace("\r\n", "\n"))
        except tomllib.TOMLDecodeError as exc:
            raise ConfigWriteError(
                f"备份不是合法 TOML，拒绝恢复: {src} —— {exc}") from exc
        pre = self.backup()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(self.path, payload, new_mode=self.new_mode,
                          preserve_mode=self.preserve_mode)
        readback = self.load()
        if readback != parsed:
            raise ConfigWriteError(
                f"恢复后回读不一致（恢复前备份：{pre or '无'}）: {self.path}")
        return {"restored_from": str(src), "pre_backup": str(pre) if pre else None,
                "verified": True}

    def backups(self, *, limit: int = CONFIG_BACKUPS_DEFAULT_LIMIT,
                cursor: str | None = None) -> dict:
        """分页列出备份（单源；稳定 keyset=(mtime, name) 倒序）。

        返回 `{"items": [{name, mtime, size}], "next_cursor", "has_more"}`；
        不返回绝对路径。`limit` 默认 50、上限 500；`limit<=0`/非法类型与
        非法 cursor fail-visible。仅读取备份目录，不改变备份格式/保留策略；
        分页扫描保持 O(limit) 内存（只保留当前页候选）。
        """
        size = validate_backups_limit(limit)
        directory = backup_path(
            self.path, kind=self.kind, root=self.backup_root).parent
        from deeparche.product.orch.session_service import (
            cursor_scope,
            decode_page_cursor,
            encode_page_cursor,
        )
        scope = cursor_scope(str(directory))
        after: tuple[float, str] | None = None
        if cursor is not None:
            data = decode_page_cursor(
                cursor, kind="config_backups", scope=scope)
            key = data.get("k")
            if not isinstance(key, list) or len(key) != 2:
                raise ValueError("非法 cursor")
            raw_mtime, raw_name = key
            if (isinstance(raw_mtime, bool)
                    or not isinstance(raw_mtime, (int, float))
                    or not math.isfinite(float(raw_mtime))
                    or not isinstance(raw_name, str) or not raw_name):
                raise ValueError("非法 cursor")
            after = (float(raw_mtime), raw_name)
        if not directory.is_dir():
            return {"items": [], "next_cursor": None, "has_more": False}
        keep = size + 1
        heap: list[tuple[tuple[float, str], int]] = []
        for path in directory.glob("*.bak.*"):
            if not path.is_file():
                continue
            try:
                st = path.stat()
            except OSError:
                continue
            mtime = float(st.st_mtime)
            if not math.isfinite(mtime):
                continue
            key = (mtime, path.name)
            if after is not None and key >= after:
                continue
            item = (key, int(st.st_size))
            if len(heap) < keep:
                heapq.heappush(heap, item)
            elif item > heap[0]:
                heapq.heapreplace(heap, item)
        ordered = sorted(heap, key=lambda item: item[0], reverse=True)
        has_more = len(ordered) > size
        page = ordered[:size]
        items = [
            {"name": key[1], "mtime": key[0], "size": size_bytes}
            for key, size_bytes in page
        ]
        next_cursor = None
        if has_more and page:
            last_key = page[-1][0]
            next_cursor = encode_page_cursor({
                "v": 1, "kind": "config_backups", "scope": scope,
                "k": [float(last_key[0]), str(last_key[1])],
            })
        return {
            "items": items,
            "next_cursor": next_cursor,
            "has_more": bool(has_more),
        }

    # ------------------------------------------------------------------ 写
    def write_sections(self, sections: dict[str, dict[str, Any]], *,
                       readback: bool = True) -> dict:
        """批量写节键：**先备份** → 单次 `upsert_toml_keys` → 可选回读。

        返回 `backup` / `written`（节名列表）；`readback=True` 时追加
        `verified` 与 `readback` 全量数据。
        """

        if not sections:
            # 无操作：不产生备份、不触碰原文件（空段不是一次写入）。
            return {"backup": None, "written": [], "text": "", "changed": False}
        pre = self.backup()
        text = upsert_toml_keys(
            self.path, sections, new_mode=self.new_mode,
            preserve_mode=self.preserve_mode)
        result: dict[str, Any] = {
            "backup": str(pre) if pre else None,
            "written": list(sections),
            "text": text,
            "changed": True,
        }
        if readback:
            data = self.load()
            verified = True
            for section, kv in sections.items():
                cur: Any = data
                for part in (section.split(".") if section else []):
                    if not isinstance(cur, dict) or part not in cur:
                        verified = False
                        break
                    cur = cur[part]
                else:
                    if not isinstance(cur, dict):
                        verified = False
                    else:
                        for key, value in kv.items():
                            if cur.get(key, _MISSING) != value:
                                verified = False
                                break
            result["verified"] = verified
            result["readback"] = data
        return result

    def set(self, key_path: str, value: Any) -> dict:
        """设值（**先备份** → 行级手术写入 → 回读校验）。"""
        section, key = split_key_path(key_path)
        if not section:
            raise ValueError(
                f"统一管理器要求完整节路径（如 display.verbose），收到 {key_path!r}")
        try:
            current = self.get(key_path, default=_MISSING)
        except Exception as exc:  # noqa: BLE001 —— 非法 TOML 在写前可见拒绝
            raise ConfigWriteError(f"非法 TOML：{exc}") from exc
        if current == value:
            # 无操作：同值写入不备份、不重写文件（避免“无变化也堆备份”）。
            return {"key": key_path, "value": value, "readback": current,
                    "verified": True, "backup": None, "changed": False}
        pre = self.backup()
        upsert_toml_keys(self.path, {section: {key: value}},
                         new_mode=self.new_mode,
                         preserve_mode=self.preserve_mode)
        got = self.get(key_path, default=_MISSING)
        return {"key": key_path, "value": value, "readback": got,
                "verified": got == value, "backup": str(pre) if pre else None,
                "changed": True}

    def set_env_ref(self, key_path: str, env_key: str, value: str, *,
                    env_path: str | os.PathLike[str],
                    overwrite: bool = False) -> EnvRefWriteResult:
        """显式写 env-ref：`.env` 写值 + TOML 写 `${KEY}`（冲突零写入）。

        - `env_path` 必须显式传入（不从 `self.path` 猜）；
        - 同 key 同值幂等；同 key 异值默认 conflict（零写入），`overwrite=True`
          才覆盖 `.env`；
        - 目标字段原为 `${OTHER}` ⇒ 写新 `${KEY}` 并返回 `previous_ref`；
        - 目标字段为字面量 ⇒ 显式写入才覆盖为 `${KEY}`（不迁移其他字段）；
        - `shared_refs` = 其他引用同一 env_key 的配置路径；
        - `process_env_present` = env_key 是否存在于 os.environ；
        - 写前备份 `.env`/TOML、写后回读、失败整体回滚；错误不含 secret 值。
        """
        env_p = Path(env_path) if env_path is not None else None
        env_key_text = str(env_key)
        config_ref = "${" + env_key_text + "}"
        process_present = env_key_text in os.environ

        def _fail(code: str, message: str, *, existing_kind: str = "",
                  previous_ref: str | None = None,
                  shared_refs: tuple[str, ...] = (),
                  retry_hints: tuple[str, ...] = (),
                  ) -> EnvRefWriteResult:
            return EnvRefWriteResult(
                ok=False, changed=False, key_path=str(key_path),
                env_key=env_key_text,
                env_path=str(env_p) if env_p is not None else "",
                config_path=str(self.path), config_ref=config_ref,
                previous_ref=previous_ref, shared_refs=tuple(shared_refs),
                process_env_present=process_present,
                conflict=EnvRefConflict(
                    code=code, message=message, env_key=env_key_text,
                    env_path=str(env_p) if env_p is not None else "",
                    config_path=str(self.path), key_path=str(key_path),
                    existing_kind=existing_kind, previous_ref=previous_ref,
                    shared_refs=tuple(shared_refs),
                    retry_hints=tuple(retry_hints)))

        if env_p is None or not str(env_path).strip():
            return _fail("env_path_invalid", "env_path 必须显式指定",
                         retry_hints=("provide_env_path",))
        if env_p.exists() and env_p.is_dir():
            return _fail("env_path_invalid", f"env_path 是目录：{env_p}",
                         retry_hints=("fix_env_path",))
        if not isinstance(env_key, str) or not _ENV_KEY_RE.fullmatch(env_key):
            return _fail(
                "env_key_invalid",
                f"env_key 非法：{env_key!r}（需 [A-Za-z_][A-Za-z0-9_]*）",
                retry_hints=("fix_env_key", "choose_new_env_key"))
        if (not isinstance(value, str) or not value or "\x00" in value
                or "\r" in value or "\n" in value or value != value.strip()):
            return _fail(
                "env_value_invalid",
                "value 必须是非空单行字符串（无 NUL/换行/首尾空白）",
                retry_hints=("fix_value",))
        section, key = split_key_path(key_path)
        if not section:
            return _fail(
                "config_key_invalid",
                f"需要完整节路径（如 providers.x.api_key）：{key_path!r}",
                retry_hints=("fix_key_path",))
        try:
            data = self.load()
        except Exception as exc:  # noqa: BLE001 —— 非法 TOML 写前可见拒绝
            return _fail("config_invalid",
                         f"目标 TOML 非法：{self.path} —— {exc}",
                         retry_hints=("fix_config",))
        current = self.get(key_path, default=_MISSING)
        previous_ref = _env_ref_of(current) if current is not _MISSING else None
        shared = _shared_refs(data, env_key, exclude_path=str(key_path))
        try:
            _entries, env_values, dups = _read_env_entries_strict(env_p)
        except (OSError, UnicodeError) as exc:
            return _fail("env_read_failed",
                         f"无法读取 .env：{env_p} —— {exc}",
                         previous_ref=previous_ref, shared_refs=shared,
                         retry_hints=("fix_env_path",))
        if env_key in dups:
            return _fail(
                "env_duplicate", f".env 存在重复同名行：{env_key}",
                existing_kind="duplicate", previous_ref=previous_ref,
                shared_refs=shared, retry_hints=("repair_env_file",))
        env_exists = env_key in env_values
        env_current = env_values.get(env_key)
        if env_exists and env_current != value and not overwrite:
            return _fail(
                "env_key_conflict",
                f".env 已存在 {env_key} 且值不同（未写入）",
                existing_kind="different_value", previous_ref=previous_ref,
                shared_refs=shared,
                retry_hints=("choose_new_env_key", "explicit_overwrite"))
        env_changed = (not env_exists) or (env_current != value)
        config_changed = not (
            isinstance(current, str) and current.strip() == config_ref)
        if not env_changed and not config_changed:
            return EnvRefWriteResult(
                ok=True, changed=False, key_path=str(key_path),
                env_key=env_key_text, env_path=str(env_p),
                config_path=str(self.path), config_ref=config_ref,
                previous_ref=previous_ref, shared_refs=shared,
                process_env_present=process_present, verified=True)
        old_env = _snapshot_file(env_p)
        old_config = _snapshot_file(self.path)
        backup_env: Path | None = None
        backup_config: Path | None = None
        try:
            if env_changed:
                backup_env = _backup_env_file(
                    env_p, root=self.backup_root)
                from deeparche.product.orch.env import write_env_value
                write_env_value(env_p, env_key, value)
            if config_changed:
                backup_config = self.backup()
                upsert_toml_keys(
                    self.path, {section: {key: config_ref}},
                    new_mode=self.new_mode, preserve_mode=self.preserve_mode)
            from deeparche.product.orch.env import read_env_file
            if read_env_file(env_p).get(env_key) != value:
                raise ConfigWriteError("env 回读不一致")
            got = self.get(key_path, default=_MISSING)
            if not (isinstance(got, str) and got.strip() == config_ref):
                raise ConfigWriteError("TOML 回读不一致")
        except Exception as exc:  # noqa: BLE001 —— 失败整体回滚
            errors: list[str] = []
            for path, snap, mode in (
                    (env_p, old_env, 0o600),
                    (self.path, old_config, self.new_mode)):
                try:
                    _restore_file(path, snap, new_mode=mode)
                except Exception as rexc:  # noqa: BLE001
                    errors.append(f"{path}: {type(rexc).__name__}: {rexc}")
            message = f"写入失败已回滚：{type(exc).__name__}: {exc}"
            if errors:
                message += "；回滚未完成：" + "；".join(errors)
            return _fail("write_failed", message, previous_ref=previous_ref,
                         shared_refs=shared, retry_hints=("retry",))
        return EnvRefWriteResult(
            ok=True, changed=True, key_path=str(key_path),
            env_key=env_key_text, env_path=str(env_p),
            config_path=str(self.path), config_ref=config_ref,
            previous_ref=previous_ref, shared_refs=shared,
            process_env_present=process_present,
            backup_env=str(backup_env) if backup_env else None,
            backup_config=str(backup_config) if backup_config else None,
            verified=True)

    def unset(self, key_path: str, *, cleanup_env: bool = False,
              env_path: str | os.PathLike[str] | None = None) -> dict:
        """删键（**只删该键所在行**——保留注释/同节其它键/顺序；先备份）。

        `cleanup_env=False`（默认）只删 TOML、保留 `.env`；`cleanup_env=True`
        需显式 `env_path`，仅当目标值为 `${KEY}` 且无其他字段共享该 ref 时
        才删除 `.env` 同名行；仍有 shared refs ⇒ conflict 零写入。
        """
        section, key = split_key_path(key_path)
        if not self.path.is_file():
            return {"key": key_path, "removed": False, "backup": None,
                    "changed": False, "ok": True, "previous_ref": None,
                    "shared_refs": (), "env_remaining": None,
                    "conflict": None}
        try:
            data = self.load()
            current = self.get(key_path, default=_MISSING)
        except Exception as exc:  # noqa: BLE001 —— 非法 TOML 在写前可见拒绝
            raise ConfigWriteError(f"非法 TOML：{exc}") from exc
        previous_ref = _env_ref_of(current) if current is not _MISSING else None
        shared = (_shared_refs(data, previous_ref, exclude_path=str(key_path))
                  if previous_ref else ())
        if current == _MISSING:
            # 无操作：键本就不存在 ⇒ 不备份、不重写。
            return {"key": key_path, "removed": False, "backup": None,
                    "changed": False, "ok": True, "previous_ref": None,
                    "shared_refs": (), "env_remaining": None,
                    "conflict": None}
        if cleanup_env:
            if env_path is None or not str(env_path).strip():
                raise ValueError("cleanup_env=True 需要显式 env_path")
            env_p = Path(env_path)
            if previous_ref and shared:
                return {
                    "key": key_path, "removed": False, "backup": None,
                    "changed": False, "ok": False,
                    "previous_ref": previous_ref, "shared_refs": shared,
                    "env_remaining": True,
                    "conflict": {
                        "code": "env_shared_refs",
                        "message": (f"{previous_ref} 仍被其他字段引用："
                                    + ", ".join(shared)),
                        "env_key": previous_ref, "env_path": str(env_p),
                        "config_path": str(self.path),
                        "key_path": str(key_path),
                        "shared_refs": shared,
                        "retry_hints": ("remove_shared_refs",),
                    },
                }
            if previous_ref:
                try:
                    _entries, env_values, dups = _read_env_entries_strict(env_p)
                except (OSError, UnicodeError) as exc:
                    return {
                        "key": key_path, "removed": False, "backup": None,
                        "changed": False, "ok": False,
                        "previous_ref": previous_ref, "shared_refs": (),
                        "env_remaining": None,
                        "conflict": {
                            "code": "env_read_failed",
                            "message": f"无法读取 .env：{env_p} —— {exc}",
                            "env_key": previous_ref,
                            "env_path": str(env_p),
                            "config_path": str(self.path),
                            "key_path": str(key_path),
                            "retry_hints": ("fix_env_path",),
                        },
                    }
                if previous_ref in dups:
                    return {
                        "key": key_path, "removed": False, "backup": None,
                        "changed": False, "ok": False,
                        "previous_ref": previous_ref, "shared_refs": (),
                        "env_remaining": True,
                        "conflict": {
                            "code": "env_duplicate",
                            "message": f".env 存在重复同名行：{previous_ref}",
                            "env_key": previous_ref,
                            "env_path": str(env_p),
                            "config_path": str(self.path),
                            "key_path": str(key_path),
                            "retry_hints": ("repair_env_file",),
                        },
                    }
                env_has = previous_ref in env_values
            else:
                env_has = False
            old_env = _snapshot_file(env_p)
            old_config = _snapshot_file(self.path)
            backup_env: Path | None = None
            backup_config: Path | None = None
            try:
                backup_config = self.backup()
                self._remove_key_line(section, key)
                if previous_ref and env_has:
                    backup_env = _backup_env_file(
                        env_p, root=self.backup_root)
                    from deeparche.product.orch.env import remove_env_value
                    remove_env_value(env_p, previous_ref)
                if self.get(key_path, default=_MISSING) != _MISSING:
                    raise ConfigWriteError("TOML 回读仍存在该键")
                if previous_ref and env_has:
                    from deeparche.product.orch.env import read_env_file
                    if previous_ref in read_env_file(env_p):
                        raise ConfigWriteError("env 回读仍存在该键")
            except Exception as exc:  # noqa: BLE001 —— 失败整体回滚
                errors: list[str] = []
                for path, snap, mode in (
                        (env_p, old_env, 0o600),
                        (self.path, old_config, self.new_mode)):
                    try:
                        _restore_file(path, snap, new_mode=mode)
                    except Exception as rexc:  # noqa: BLE001
                        errors.append(f"{path}: {type(rexc).__name__}: {rexc}")
                return {
                    "key": key_path, "removed": False, "backup": None,
                    "changed": False, "ok": False,
                    "previous_ref": previous_ref, "shared_refs": (),
                    "env_remaining": None,
                    "conflict": {
                        "code": "write_failed",
                        "message": (f"删除失败已回滚：{type(exc).__name__}: {exc}"
                                    + ("；回滚未完成：" + "；".join(errors)
                                       if errors else "")),
                        "env_key": previous_ref or "",
                        "env_path": str(env_p),
                        "config_path": str(self.path),
                        "key_path": str(key_path),
                        "retry_hints": ("retry",),
                    },
                }
            return {
                "key": key_path, "removed": True,
                "backup": str(backup_config) if backup_config else None,
                "changed": True, "ok": True, "previous_ref": previous_ref,
                "shared_refs": (),
                "env_remaining": (False if previous_ref else None),
                "backup_env": str(backup_env) if backup_env else None,
                "verified": True, "conflict": None,
            }
        pre = self.backup()
        self._remove_key_line(section, key)
        return {"key": key_path, "removed": True,
                "backup": str(pre) if pre else None,
                "changed": True, "ok": True, "previous_ref": previous_ref,
                "shared_refs": shared, "env_remaining": None,
                "readback": self.get(key_path, default=_MISSING),
                "conflict": None}

    def _remove_key_line(self, section: str, key: str) -> bool:
        """行级删除指定节键（保留注释/同节其它键/顺序/换行风格；返回是否删除）。

        读取用 bytes + UTF-8 解码（与 restore 同源），保留原文 CRLF/LF
        换行风格与既有 mode；无目标键时保持不写盘。
        """
        text = self.path.read_bytes().decode("utf-8")
        nl = "\r\n" if "\r\n" in text else "\n"
        plain = text.replace("\r\n", "\n")
        cur_section = ""
        keep: list[str] = []
        removed = False
        for line in plain.split("\n"):
            stripped = line.strip()
            if stripped.startswith("[") and stripped.endswith("]"):
                cur_section = stripped[1:-1].strip()
            elif (cur_section == section and not stripped.startswith("#")
                  and "=" in stripped
                  and stripped.split("=", 1)[0].strip() == key):
                removed = True
                continue
            keep.append(line)
        if not removed:
            return False
        atomic_write_text(self.path, nl.join(keep), new_mode=self.new_mode,
                          preserve_mode=self.preserve_mode)
        return True


class _Missing:
    def __repr__(self) -> str:            # 测试友好（可见"缺失"）
        return "<missing>"

    def __eq__(self, other: object) -> bool:
        return isinstance(other, _Missing)

    def __hash__(self) -> int:
        return hash("<missing>")


_MISSING = _Missing()
