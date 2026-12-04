"""配置写回（2026-09-30 新建）——**唯一的 TOML 写入口**（路径单一）。

为什么需要它：
- 用户反馈「切换审批模式**配置文件不同步**」、审计发现「8 项展示偏好只活在
  localStorage」——根因是**仓库没有写配置的能力**（`tomllib` 只读、零新 pip
  不允许引入 `tomli_w`）。
- 于是出现两种坏结果：① 设置改完重启即失效；② 各处自行拼字符串写文件 →
  破坏注释/键序/换行风格，甚至写出半截文件。

设计要点（对齐 `.tasks/DOING/审批模式持久化与UI设计-20260930.md` §2）：
- **行级外科手术**：只在目标 `[section]` 内替换/新增目标键行；**保留注释、
  未知键、键序、空行**；其它内容逐字不动。
- **字节写 + 原子替换**：临时文件 `os.replace`（同目录保证同文件系统）；
  **继承原文件换行风格**（仓库 toml 用 CRLF、用户级可能是 LF——实测必须探测，
  不能统一）。
- **拒写优先**：目标文件 TOML 非法 → **直接抛错不写**（宁可不落盘，不破坏用户配置）。
- **幂等**：同样的键值重复写不产生新行、不改动其它行。
- TOML 值渲染：`bool` → `true/false`；`str` → 基本字符串（`json.dumps`
  转义，`ensure_ascii=False` 保中文可读）；`int/float` → 字面量。

零新 pip：只用标准库（`json` / `os` / `pathlib` / `re` / `tomllib`）。
"""

from __future__ import annotations

import json
import os
import re
import stat
import time
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from deeparche.core.atomic import replace_with_retry

import tomllib

__all__ = [
    "ConfigWriteError",
    "atomic_write_text",
    "parse_toml_literal",
    "render_toml_value",
    "remove_toml_section",
    "upsert_toml_keys",
]


class ConfigWriteError(RuntimeError):
    """配置写回失败（TOML 非法 / 目标不可写 / 值不可渲染）。"""


def render_toml_value(value: Any) -> str:
    """把 Python 值渲染为 TOML 字面量（标量 + 数组 + 内联表）。

    配置组合的 `replace + []` 需要可写回空数组；数组/映射整体渲染，
    不展开成多行（`upsert_toml_keys` 的行级手术依赖单行值）。
    """
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(render_toml_value(v) for v in value) + "]"
    if isinstance(value, Mapping):
        parts = []
        for k, v in value.items():
            key = str(k)
            rendered_key = (key if re.fullmatch(r"[A-Za-z0-9_-]+", key)
                            else json.dumps(key, ensure_ascii=False))
            parts.append(f"{rendered_key} = {render_toml_value(v)}")
        return "{ " + ", ".join(parts) + " }" if parts else "{}"
    raise ConfigWriteError(f"不支持的值类型: {type(value).__name__}")


def parse_toml_literal(token: str) -> Any:
    """解析 `/config set` 的字面量（标量 / 数组 / 内联表）。

    - 合法 TOML 值 → 对应 Python 值（含 `[]`、`["a"]`、`true`、数字、
      带转义字符串）；
    - 裸字符串（如 `extend`）→ 原样字符串（保持既有 CLI 便利）；
    - 以 `[`/`{` 开头但 TOML 非法 → 可见 `ConfigWriteError`（不静默当字符串）。
    """
    text = str(token).strip()
    if not text:
        return ""
    try:
        return tomllib.loads("value = " + text)["value"]
    except Exception as exc:  # noqa: BLE001 —— 统一转成可见写错误
        if text[:1] in ("[", "{"):
            raise ConfigWriteError(
                f"非法 TOML 字面量: {text!r}（{exc}）") from exc
        return text


def _detect_newline(text: str) -> str:
    """探测换行风格（保留原文件风格——实测仓库 CRLF / 用户级 LF 并存）。"""
    return "\r\n" if "\r\n" in text else "\n"


def atomic_write_text(path: str | os.PathLike[str], text: str, *,
                      newline: str | None = None,
                      new_mode: int = 0o644,
                      preserve_mode: bool = True) -> None:
    """**字节写 + 原子替换**（不继承平台默认换行——显式定 newline）。

    参数：
        path: 目标文件（`str` / `PathLike` 均可——**统一收口**，调用方常给 str）
        text: 完整内容（`\\n` 分隔）
        newline: 换行风格（缺省从 `text` 探测）
        new_mode: 目标不存在或 `preserve_mode=False` 时的新文件 mode
        preserve_mode: 已存在文件保留原权限位（默认；不静默降级/升级）

    POSIX 在 replace 前对临时文件 chmod；Windows 为 best-effort（不承诺 ACL）。
    """
    path = Path(path)
    nl = newline or _detect_newline(text)
    data = text.replace("\r\n", "\n").replace("\n", nl).encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and preserve_mode:
        try:
            effective_mode = stat.S_IMODE(path.stat().st_mode)
        except OSError:
            effective_mode = new_mode
    else:
        effective_mode = new_mode
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        with open(tmp, "wb") as fh:
            fh.write(data)
        try:
            os.chmod(tmp, effective_mode)
        except OSError:
            if os.name != "nt":
                raise
            # Windows: chmod 仅 best-effort（不承诺 NTFS ACL）。
        replace_with_retry(tmp, path)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


_SECTION_RE = re.compile(r"^\s*\[([^\]]+)\]\s*(?:#.*)?$")


def _section_bounds(lines: list[str], section: str) -> tuple[int, int] | None:
    """返回 `[section]` 的行号区间 `(header_idx, end_idx)`；不存在返回 None。

    `end_idx` = 下一个节头之前（文件尾则 len）。
    """
    header = None
    for i, line in enumerate(lines):
        m = _SECTION_RE.match(line)
        if not m:
            continue
        if header is None:
            if m.group(1).strip() == section:
                header = i
        else:
            return header, i
    return (header, len(lines)) if header is not None else None


def _key_line_re(key: str) -> re.Pattern[str]:
    # 只匹配**键行**（行首键名 + 等号），不碰注释里的同名文本
    return re.compile(rf"^(\s*){re.escape(key)}\s*=")


def upsert_toml_keys(path: str | os.PathLike[str],
                     sections: dict[str, dict[str, Any]], *,
                     new_mode: int = 0o644,
                     preserve_mode: bool = True) -> str:
    """在 `path` 中按节写入/替换键值（**行级**，保留注释与未知键）。

    参数：
        path: 目标 TOML 文件（不存在则创建）
        sections: `{"approval": {"enabled": False}, "model_calls.reviewer": {...}}`
        new_mode / preserve_mode: 透传 `atomic_write_text` 的 mode 语义

    返回：
        写回后的文本

    异常：
        ConfigWriteError —— 目标 TOML 非法（**拒写**）、值类型不支持、无写权限
    """
    text = ""
    path = Path(path)                      # 统一收口：str/PathLike → Path
    if path.is_file():
        raw = path.read_bytes()
        text = raw.decode("utf-8")
        try:
            # 校验用**归一化文本**：`tomllib.loads()` 只吃 `\n` 分隔的 str
            # （CRLF 的 `\r` 会被判为非法字符）——而写回时**保持原风格**。
            # 实测教训：不归一化会导致"所有 CRLF 配置（含仓库自带 TOML）
            # 一律拒写"，持久化整体不可用。
            tomllib.loads(text.replace("\r\n", "\n"))
        except tomllib.TOMLDecodeError as exc:      # 拒写：不破坏用户配置
            raise ConfigWriteError(
                f"目标 TOML 非法，拒绝写入（避免破坏配置）: {path} —— {exc}") from exc

    nl = _detect_newline(text)
    # **先归一化再分行**：CRLF 文本 `split("\n")` 会让每行残留 `\r`，
    # 写回时 join("\r\n") 就变成 `\r\r\n`（破坏配置且非幂等）——实测踩过。
    lines = text.replace("\r\n", "\n").split("\n")
    if lines and lines[-1] == "":
        lines.pop()                                 # 末尾空串是 split 产物
    if lines and lines[-1].strip() == "":
        lines.pop()                                 # 去掉尾部空行，稍后统一补

    for section, kv in sections.items():
        for key, value in kv.items():
            rendered = render_toml_value(value)
            bounds = _section_bounds(lines, section)
            if bounds is None:
                # 新建节：尾部追加（保持文件可读性——节前留一个空行）
                if lines and lines[-1].strip() != "":
                    lines.append("")
                lines.append(f"[{section}]")
                lines.append(f"{key} = {rendered}")
                continue
            head, end = bounds
            pat = _key_line_re(key)
            replaced = False
            for i in range(head + 1, end):
                m = pat.match(lines[i])
                if m:
                    indent = m.group(1)
                    lines[i] = f"{indent}{key} = {rendered}"   # 原行内注释被替换（值已变，注释可能失义）
                    replaced = True
                    break
            if not replaced:
                lines.insert(head + 1, f"{key} = {rendered}")

    out = nl.join(lines) + nl
    atomic_write_text(path, out, newline=nl, new_mode=new_mode,
                      preserve_mode=preserve_mode)
    return out


def remove_toml_section(path: str | os.PathLike[str], section: str) -> bool:
    """删除整个 `[section]` 节（**行级手术**——保留其它节/注释/顺序）。

    节判定与 `_section_bounds` 同源（节头行 → 下一节头前）；连同紧随节头的
    前置空行一并收走（新建节时本写入口留过一个空行——保持整洁幂等）。
    仅删**机器写入**的节（如 `[workspace."<路径>"]` 条目）——用户手写注释
    若在节内会随节删除（用前先 `backup`——ConfigManager 同款纪律）。

    Returns:
        True = 删除到内容；False = 节不存在（幂等成功）。
    """
    text = ""
    path = Path(path)
    if not path.is_file():
        return False
    raw = path.read_bytes()
    text = raw.decode("utf-8")
    try:
        tomllib.loads(text.replace("\r\n", "\n"))
    except tomllib.TOMLDecodeError as exc:
        raise ConfigWriteError(
            f"目标 TOML 非法，拒绝写入（避免破坏配置）: {path} —— {exc}") from exc
    nl = _detect_newline(text)
    lines = text.replace("\r\n", "\n").split("\n")
    bounds = _section_bounds(lines, section)
    if bounds is None:
        return False
    head, end = bounds
    start = head
    if start > 0 and lines[start - 1].strip() == "":
        start -= 1                            # 收走节前空行（新建节的统一补行）
    del lines[start:end]
    out = nl.join(lines) + nl
    atomic_write_text(path, out, newline=nl)
    return True
