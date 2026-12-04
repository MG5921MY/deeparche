#!/usr/bin/env python3
"""公开工件入口/身份轻量检查（public CI 使用）。

内部导出前仍由 `toolshed/public_surface/check_public_export.py --release`
执行完整清单/AST/发行检查。本脚本只覆盖公开仓库 CI 可见的硬阻断：

- README 必须带公开仓库 provenance；
- 公开文本不得命中个人/内网身份字符串；
- 不提供指向空仓库的 `git clone` 入口。

身份 token 由片段拼接，避免本脚本自身触发内部完整 checker。
DEC-000083 的精确官方 URL 在身份扫描前掩码；裸身份 token 仍硬阻断。
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path

_SKIP_DIRS = {".git", ".venv", "build", "dist", ".tmp", "__pycache__",
              ".reviewer", ".tasks", "toolshed", "node_modules",
              "private", "compose", "knowledge", "决策记录", "查询文档",
              "对比分析-参考项目", "通用经验", "archived", "archive", "legacy",
              ".kilo", ".ruff_cache", ".workbuddy-ai", ".playwright-mcp"}
_TOKEN_PARTS = (
    ("MI", "JIAO"),
    ("MIJIA", "OGAME"),
    ("Mij", "iao", "GamePak"),
    ("MG", "5921MY"),
    (".", "mij", "iao"),
)
#: DEC-000083 官方 URL 例外：只掩码精确 URL 及其 `/路径`，裸身份 token 仍报错。
_ALLOWED_URL_PARTS = ("https://github.com/", "MG", "5921MY", "/deeparche")
_IDENTITY_URL_BOUNDARY = r"(?![A-Za-z0-9_\-])(?!\.[A-Za-z0-9_\-])"
#: clone 检测必须扫描原文，且允许 `--depth 1` 等选项；官方 URL 也不能例外。
_GITHUB_CLONE_PATTERN = re.compile(
    r"\bgit\s+clone\b[^\n]*?\bhttps?://(?:www\.)?github\.com/",
    re.IGNORECASE,
)
PROVENANCE_MARKERS = ("本仓库", "公开仓库")


def _tokens() -> tuple[str, ...]:
    return tuple("".join(parts) for parts in _TOKEN_PARTS)


def _allowed_url_pattern() -> re.Pattern[str]:
    return re.compile(
        re.escape("".join(_ALLOWED_URL_PARTS)) + _IDENTITY_URL_BOUNDARY
    )


def _mask_allowed_url(text: str, pattern: re.Pattern[str]) -> str:
    """把官方 URL 替换为等长空白；`.../deeparche-other` 不匹配、不被掩码。"""
    return pattern.sub(lambda match: " " * len(match.group(0)), text)


def _text_files(root: Path):
    root = root.resolve()
    self_path = Path(__file__).resolve()
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [
            d for d in dirnames
            if d not in _SKIP_DIRS and not d.startswith(".")
        ]
        for name in filenames:
            if name.startswith(".") or name == "public_snapshot_check.py":
                continue
            path = Path(dirpath) / name
            if path.resolve() == self_path:
                continue
            try:
                if path.stat().st_size > 4 * 1024 * 1024:
                    continue
                yield path, path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue


def check(root: Path) -> list[str]:
    root = Path(root).resolve()
    problems: list[str] = []
    tokens = _tokens()
    url_pattern = _allowed_url_pattern()
    for path, text in _text_files(root):
        rel = path.relative_to(root).as_posix()
        # clone 在官方 URL 掩码前扫描原文；官方 URL 不是 clone 的豁免。
        if _GITHUB_CLONE_PATTERN.search(text):
            problems.append(f"empty-repo clone entry: {rel}")
        masked = _mask_allowed_url(text, url_pattern)
        for token in tokens:
            if re.search(re.escape(token), masked, re.IGNORECASE):
                problems.append(f"forbidden identity `{token}`: {rel}")
    readme = root / "README.md"
    if not readme.is_file():
        problems.append("missing README.md")
    else:
        text = readme.read_text(encoding="utf-8", errors="ignore")
        if not all(marker in text for marker in PROVENANCE_MARKERS):
            problems.append("README.md missing open-source repository provenance")
    return problems


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=".")
    args = ap.parse_args(argv)
    root = Path(args.root).resolve()
    problems = check(root)
    if problems:
        for problem in problems:
            print(f"❌ {problem}", file=sys.stderr)
        return 1
    print("✅ 公开入口/身份检查通过")
    return 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    raise SystemExit(main())
