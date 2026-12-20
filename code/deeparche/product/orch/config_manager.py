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
import shutil
import warnings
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
        """改前备份（原文件不存在 → `None`，不产生空备份）。"""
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
        payload = src.read_text(encoding="utf-8")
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

    def unset(self, key_path: str) -> dict:
        """删键（**只删该键所在行**——保留注释/同节其它键/顺序；先备份）。"""
        section, key = split_key_path(key_path)
        if not self.path.is_file():
            return {"key": key_path, "removed": False, "backup": None,
                    "changed": False}
        try:
            current = self.get(key_path, default=_MISSING)
        except Exception as exc:  # noqa: BLE001 —— 非法 TOML 在写前可见拒绝
            raise ConfigWriteError(f"非法 TOML：{exc}") from exc
        if current == _MISSING:
            # 无操作：键本就不存在 ⇒ 不备份、不重写。
            return {"key": key_path, "removed": False, "backup": None,
                    "changed": False}
        pre = self.backup()
        text = self.path.read_text(encoding="utf-8")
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
        atomic_write_text(self.path, nl.join(keep), new_mode=self.new_mode,
                          preserve_mode=self.preserve_mode)
        return {"key": key_path, "removed": removed,
                "backup": str(pre) if pre else None,
                "changed": removed,
                "readback": self.get(key_path, default=_MISSING)}


class _Missing:
    def __repr__(self) -> str:            # 测试友好（可见"缺失"）
        return "<missing>"

    def __eq__(self, other: object) -> bool:
        return isinstance(other, _Missing)

    def __hash__(self) -> int:
        return hash("<missing>")


_MISSING = _Missing()
