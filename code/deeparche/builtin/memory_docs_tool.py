"""memory_docs 工具——project/global Markdown 文档记忆（只读）。

设计（2026-12-30 PLAN-000526 / OUT-000891）
-----------------------------------------
- **scope 固定 project/global**（无 session）；search 缺省 all，read 必须
  显式单一 scope；
- **只读**：只做 search/read，无 save/forget；文档由 file 工具维护；
- **目录根注入**：builtin 不拼产品路径；装配方按 scope 注入 documents 根
  （项目级/用户级分别由产品 paths 单源提供）；
- **共享检索底座**：检索/评分/CJK/片段/limit/结果格式全部调用
  `_memory_search`；本模块只负责 Markdown 扫描、chunk、行号与路径 containment；
- **安全剪枝**：隐藏目录/文件、`.git`、二进制/NUL、超大、越界 symlink 跳过；
- **不自动注入**：不改 system/tools schema、不写上下文——模型主动调用。

职责：builtin 薄封装；不 import product 层、不拼产品路径。
"""

from __future__ import annotations

import os
import stat
from collections.abc import Mapping
from pathlib import Path

from deeparche.builtin._memory_search import (
    ResultEntry,
    render_results,
    require_query,
    search_texts,
)
from deeparche.builtin.limits import ToolLimits
from deeparche.core.tools import ToolRegistry

#: 文档 scope（无 session）
DOC_SCOPES = ("project", "global")

#: Markdown 后缀（小写比较）
_MARKDOWN_SUFFIXES = (".md", ".markdown")

#: chunk 聚合字符上限（单 chunk 过大时切分；无状态）
_CHUNK_MAX_CHARS = 2000


def _is_within(root_real: Path, target: Path) -> bool:
    try:
        target.relative_to(root_real)
    except ValueError:
        return False
    return True


def _chunks(text: str) -> list[tuple[int, str]]:
    """Markdown 文本 → `(起始行号 1-based, chunk 文本)` 列表。

    以空行分段；过长段按字符阈值切分；忽略全空白段。
    """
    lines = text.splitlines()
    chunks: list[tuple[int, str]] = []
    current: list[str] = []
    start = 1
    size = 0
    for lineno, line in enumerate(lines, 1):
        if not line.strip():
            if current:
                chunks.append((start, "\n".join(current)))
                current = []
                size = 0
            continue
        if not current:
            start = lineno
        current.append(line)
        size += len(line) + 1
        if size >= _CHUNK_MAX_CHARS:
            chunks.append((start, "\n".join(current)))
            current = []
            size = 0
    if current:
        chunks.append((start, "\n".join(current)))
    return chunks


def _scan_root(root: Path, max_bytes: int) -> list[tuple[str, str]]:
    """扫描单个 documents 根 → `[(根相对 posix 路径, Markdown 文本)]`。

    剪枝：隐藏目录/文件（含 `.git`）、symlink 目录不跟随、symlink 文件
    解析后必须仍在根内、二进制（NUL）、超大文件、非 UTF-8 / 不可读文件。
    """
    if not root.is_dir():
        return []
    try:
        root_real = root.resolve()
    except OSError:
        return []
    found: list[tuple[str, str]] = []
    for dirpath, dirnames, filenames in os.walk(
            root, topdown=True, followlinks=False):
        dpath = Path(dirpath)
        dirnames[:] = sorted(
            name for name in dirnames
            if not name.startswith(".")
            and not (dpath / name).is_symlink())
        for name in sorted(filenames):
            if name.startswith("."):
                continue
            if Path(name).suffix.lower() not in _MARKDOWN_SUFFIXES:
                continue
            path = dpath / name
            try:
                resolved = path.resolve(strict=True)
            except OSError:
                continue
            if not _is_within(root_real, resolved):
                continue
            try:
                info = resolved.stat()
            except OSError:
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            if max_bytes > 0 and info.st_size > max_bytes:
                continue
            try:
                raw = resolved.read_bytes()
            except OSError:
                continue
            if b"\x00" in raw:
                continue
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                continue
            try:
                rel = path.relative_to(root).as_posix()
            except ValueError:
                continue
            found.append((rel, text))
    return found


def register_memory_docs_tool(
    registry: ToolRegistry,
    *,
    doc_roots: Mapping[str, str | Path] | None = None,
    limits: ToolLimits | None = None,
) -> None:
    """注册 memory_docs 工具（模型可见——project/global Markdown 只读记忆）。

    Args:
        registry: 目标工具注册表
        doc_roots: scope → documents 根目录映射（project/global）；缺失的
            scope 显式操作可见报错、all 搜索跳过；根不存在按空处理。
        limits: ToolLimits（None = 出厂默认；复用 memory_search_limit /
            memory_snippet_chars / memory_docs_file_max_bytes / result_budget /
            memory_footer_reserve）
    """
    lim = limits or ToolLimits()
    roots: dict[str, Path] = {}
    for scope, root in (doc_roots or {}).items():
        if scope in DOC_SCOPES and root is not None:
            roots[scope] = Path(root)

    def _collect(scope: str, root: Path) -> tuple[dict[str, str],
                                                  dict[str, tuple[str, str, int, str]]]:
        docs: dict[str, str] = {}
        meta: dict[str, tuple[str, str, int, str]] = {}
        max_bytes = int(lim.memory_docs_file_max_bytes or 0)
        for rel, text in _scan_root(root, max_bytes):
            for idx, (start_line, chunk) in enumerate(_chunks(text)):
                key = f"{scope}\x1f{rel}\x1f{idx}"
                docs[key] = chunk
                meta[key] = (scope, rel, start_line, chunk)
        return docs, meta

    def _search(scope_arg: str, query: str, limit: int | None) -> str:
        try:
            q = require_query(query)
        except ValueError as exc:
            return f"错误: {exc}"
        raw = str(scope_arg or "").strip().lower()
        if raw in ("", "all"):
            targets = [s for s in DOC_SCOPES if s in roots]
        elif raw in DOC_SCOPES:
            if raw not in roots:
                return f"错误: 未配置 scope={raw} 的文档根"
            targets = [raw]
        elif raw == "session":
            return "错误: scope=session 不适用于 memory_docs（仅 project/global）"
        else:
            return f"错误: 非法 scope {raw!r}（可用: project/global/all）"
        docs: dict[str, str] = {}
        meta: dict[str, tuple[str, str, int, str]] = {}
        for scope in targets:
            scope_docs, scope_meta = _collect(scope, roots[scope])
            docs.update(scope_docs)
            meta.update(scope_meta)
        if not docs:
            return "（记忆文档为空）"
        outcome = search_texts(
            docs, q, limit=limit, default_limit=lim.memory_search_limit,
            snippet_chars=lim.memory_snippet_chars)
        if outcome.total == 0:
            return f"无匹配文档: {q}"
        results: list[ResultEntry] = []
        for cand in outcome.candidates:
            scope, rel, start_line, chunk = meta[cand.key]
            low = chunk.lower()
            positions = [low.find(term) for term in outcome.terms if term]
            positions = [pos for pos in positions if pos != -1]
            offset = min(positions) if positions else 0
            hit_line = start_line + chunk.count("\n", 0, offset)
            results.append(ResultEntry(
                scope=scope,
                locator=rel,
                line=hit_line,
                score=cand.score,
                snippet=cand.snippet,
                truncated=cand.truncated,
            ))
        return render_results(
            results, total=outcome.total, label="相关文档",
            budget=lim.result_budget,
            footer_reserve=lim.memory_footer_reserve)

    def _read(scope_arg: str, path_arg: str) -> str:
        raw_scope = str(scope_arg or "").strip().lower()
        if not raw_scope:
            return "错误: read 需要 scope 参数（project/global）"
        if raw_scope not in DOC_SCOPES:
            if raw_scope == "session":
                return ("错误: scope=session 不适用于 memory_docs"
                        "（仅 project/global）")
            return f"错误: 非法 scope {raw_scope!r}（可用: project/global）"
        root = roots.get(raw_scope)
        if root is None:
            return f"错误: 未配置 scope={raw_scope} 的文档根"
        raw_path = str(path_arg or "").strip()
        if not raw_path:
            return "错误: read 需要 path 参数"
        normalized = raw_path.replace("\\", "/")
        if (normalized.startswith("/")
                or (len(normalized) >= 2 and normalized[1] == ":")):
            return f"错误: 文档路径越界: {raw_path}"
        parts = normalized.split("/")
        if any(part in ("", ".", "..") for part in parts):
            return f"错误: 文档路径越界: {raw_path}"
        if any(part.startswith(".") for part in parts):
            return f"错误: 文档不存在: {raw_path}"
        if Path(parts[-1]).suffix.lower() not in _MARKDOWN_SUFFIXES:
            return f"错误: 仅支持 Markdown 文档（.md/.markdown）: {raw_path}"
        try:
            root_real = root.resolve()
        except OSError as exc:
            return f"错误: 文档根不可读: {raw_scope}（{exc}）"
        candidate = root.joinpath(*parts)
        try:
            resolved = candidate.resolve(strict=True)
        except FileNotFoundError:
            return f"错误: 文档不存在: {raw_path}"
        except OSError as exc:
            return f"错误: 文档不可读: {raw_path}（{exc}）"
        if not _is_within(root_real, resolved):
            return f"错误: 文档路径越界: {raw_path}"
        if not resolved.is_file():
            return f"错误: 文档不存在: {raw_path}"
        max_bytes = int(lim.memory_docs_file_max_bytes or 0)
        try:
            info = resolved.stat()
            if max_bytes > 0 and info.st_size > max_bytes:
                return f"错误: 文档损坏（超出大小上限）: {raw_path}"
            raw = resolved.read_bytes()
        except OSError as exc:
            return f"错误: 文档不可读: {raw_path}（{exc}）"
        if b"\x00" in raw:
            return f"错误: 文档损坏（二进制内容）: {raw_path}"
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            return f"错误: 文档损坏（非 UTF-8 文本）: {raw_path}"

    def _memory_docs(action: str = "search", scope: str = "", query: str = "",
                     path: str = "", limit: int | None = None) -> str:
        name = str(action or "search").strip().lower()
        if name == "search":
            return _search(scope, query, limit)
        if name == "read":
            return _read(scope, path)
        return f"错误: 非法操作 {name!r}（可用: search/read）"

    registry.add(
        name="memory_docs",
        description=(
            "只读 Markdown 文档记忆（scope=project/global，各 scope 的 documents/ 根）："
            "search 检索 / read 读取根相对 .md/.markdown 文本；文档由 file 工具维护，"
            "主动调用、不自动注入上下文；search 缺省 all，read 必须显式单一 scope"
        ),
        parameters={
            "type": "object",
            "properties": {
                "action": {"type": "string",
                           "description": "操作: search/read（缺省 search）"},
                "scope": {"type": "string",
                          "description": "文档范围: project/global（search 缺省 all；read 必填单一 scope）"},
                "query": {"type": "string",
                          "description": "search 关键词（ASCII 词 + CJK 二元组匹配）"},
                "path": {"type": "string",
                         "description": "read 的文档路径（根相对；必须位于该 scope 的 documents/ 根内）"},
                "limit": {"type": "integer",
                          "description": "search 本页条数（缺省 [tools.memory].search_limit；0=不限）"},
            },
            "required": [],
        },
        fn=_memory_docs,
        read_only=True,
        writes_local=False,
        risk_level="low",
        path_args=(),
    )
