#!/usr/bin/env python3
"""退役符号零残留守卫（2026-10-22 · P4 封板机械闭环）。

背景：P4 物理清退了 manifest/context_events/legacy 读取器后，人工 grep
"0 命中" 曾漏项（复核打回 3 处运行时缺陷）——本守卫把"零残留"变成机械
判据，扫 `code/deeparche` + `docs`：

- `FileSessionStore.save`（含词边界——不误伤 save_index）
- `load_legacy_manifest` / `load_for_resume`
- `context_events`
- `migrate_legacy_sessions`
- `分段 JSON`
- `P4: 待删`

白名单：命中**行**含 `# retired-symbol-allow`（仅限负向测试/归档引用；
`.tasks/ARCHIVE` 不在扫描根内）。生成物 `docs/feature_tree.html` 同样扫描
（源清理后必须再生成为干净态）。

耗时目标 < 1s；失败即红。
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parents[3]
_ROOTS = [
    Path(__file__).resolve().parents[1],      # code/deeparche
    _REPO / "docs",                            # repo docs（含生成 HTML）
]
_SELF = Path(__file__).resolve()
_EXTS = {".py", ".md", ".html", ".toml", ".txt", ".json", ".yaml", ".yml"}
_SKIP_DIRS = {"__pycache__", ".git", ".tmp", ".venv", "node_modules"}
_ALLOW = "retired-symbol-allow"

_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"FileSessionStore\.save\b"), "FileSessionStore.save"),
    # /new 旧真实形态：ctx.session_mgr.save(...) / session_mgr.save(...)
    # （`save\s*\(` 不误伤 `save_index(`——`_` 不是空白）
    (re.compile(r"(?:ctx\.)?session_mgr\.save\s*\("), "session_mgr.save(...)"),
    (re.compile(r"\b_legacy_save\b"), "_legacy_save"),
    (re.compile(r"load_legacy_manifest"), "load_legacy_manifest"),
    (re.compile(r"load_for_resume"), "load_for_resume"),
    (re.compile(r"context_events"), "context_events"),
    (re.compile(r"migrate_legacy_sessions"), "migrate_legacy_sessions"),
    (re.compile("分段 JSON"), "分段 JSON"),
    (re.compile(r"P4: 待删"), "P4: 待删"),
]


def scan_text(text: str, path: str = "<sample>") -> list[str]:
    """扫描单份文本（守卫核心——供负向测试直接调用）。"""
    hits: list[str] = []
    for rx, name in _PATTERNS:
        for m in rx.finditer(text):
            line_no = text.count("\n", 0, m.start()) + 1
            ls = text.rfind("\n", 0, m.start()) + 1
            le = text.find("\n", m.start())
            line_text = text[ls: le if le != -1 else len(text)]
            if _ALLOW in line_text:
                continue
            hits.append(f"{path}:{line_no}: {name}")
    return hits


def _iter_files(root: Path):
    if not root.is_dir():
        return
    for p in root.rglob("*"):
        if not p.is_file() or p.suffix.lower() not in _EXTS:
            continue
        if any(part in _SKIP_DIRS for part in p.parts):
            continue
        if p.resolve() == _SELF:
            continue
        yield p


def main() -> int:
    hits: list[str] = []
    for root in _ROOTS:
        for p in _iter_files(root):
            try:
                text = p.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            hits.extend(scan_text(text, str(p)))
    if hits:
        print("❌ 退役符号残留：")
        for h in hits[:50]:
            print("  " + h)
        print(f"共 {len(hits)} 处——清理，或仅对负向测试加 "
              f"`# {_ALLOW}`（生成 HTML 请先重生成）")
        return 1
    print("✅ 退役符号零残留（FileSessionStore.save / legacy readers / "
          "context_events / 迁移器 / 旧文档措辞）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
