"""
recall 工具——记忆目录显式检索（对齐 opencode recall / kilo recall 语义）。

设计（2026-09-13 工具默认与信息可见性批次；2026-12-23 PLAN-000483 修订）
--------------------------------------------------------------------------
- 检索记忆目录下的记忆文件（两级结构：project/ 与 timeline/——目录由
  装配方注入；builtin **不发现**产品路径）；
- 关键词匹配（大小写不敏感子串；空格分词——任一命中即算）；多词片段取
  **所有命中词的最早位置**（此前只取首词 ⇒ 首词不存在时片段错位）；
- 命中按（命中词数降序、相对路径升序）排序；输出 `[相对路径:行号] 片段`；
- 页大小 `max_hits` + `offset` 分页，页脚给总数/剩余/续查参数；
- **工具级输出预算**：按 `ToolLimits.result_budget` 预留页脚余量，先裁
  命中不裁页脚（不被内核 50k 截断吃掉续查信息）；
- 每文件 `realpath` 包含性校验（symlink 越界跳过）、单文件大小上限、
  二进制/NUL 跳过；`.git`/隐藏目录不进入遍历；
- 模型可见 schema/description **固定**（不随环境/目录/配置数值变化）；
- 只读工具（read_only=True）——安全零风险；缓存零影响。

职责：builtin 薄封装（schema + 实现本地化）；装配方传入记忆目录注册。
"""

from __future__ import annotations

import os
from pathlib import Path

from deeparche.core.tools import ToolRegistry
from deeparche.builtin.limits import ToolLimits, resolve_limit

#: 二进制/缓存后缀跳过（隐藏目录由遍历剪枝——不看名字只看层级）
SKIP_EXT = {".pyc"}


def register_recall_tool(registry: ToolRegistry, memory_dir: str | Path, *,
                         limits: ToolLimits | None = None) -> None:
    """注册 recall 工具（模型可见——记忆检索）。

    Args:
        registry: 目标工具注册表
        memory_dir: 记忆目录（**由装配方传入**；本工具不发现产品路径）
        limits: 工具默认值（None = ToolLimits() 单源默认）

    工具参数：
        query: 检索关键词（空格分词，任一命中）
        dir: 可选子目录（project / timeline/YYYY-MM-DD；缺省全目录）
        max_hits: 命中条数上限（默认见 [tools.recall].max_hits；0=不限）
        offset: 命中起始序号（0-based）

    返回：
        命中片段文本（含总数页脚；无命中返回明确提示）
    """
    memory_path = Path(memory_dir)
    lim = limits or ToolLimits()
    real_mem = os.path.realpath(str(memory_path))

    def _inside_memory(path: str) -> bool:
        """文件 realpath 必须在记忆目录内（symlink 越界 ⇒ False）。"""
        try:
            real = os.path.realpath(path)
        except OSError:
            return False
        return real == real_mem or real.startswith(real_mem + os.sep)

    def _walk_files(base: Path) -> list[Path]:
        """递归收集可检索文件（剪枝 .git/隐藏目录；跳过隐藏文件/缓存）。"""
        if not base.is_dir():
            return []
        files: list[Path] = []
        for root, dirs, names in os.walk(base):
            dirs[:] = sorted(d for d in dirs if not d.startswith("."))
            for name in sorted(names):
                if name.startswith("."):
                    continue
                if Path(name).suffix.lower() in SKIP_EXT:
                    continue
                files.append(Path(root) / name)
        return files

    def _read_text(path: Path) -> str | None:
        """读单个记忆文件（越界/超限/二进制/不可读 ⇒ None 跳过）。"""
        if not _inside_memory(str(path)):
            return None
        try:
            size = path.stat().st_size
        except OSError:
            return None
        max_bytes = int(lim.recall_file_max_bytes or 0)
        if max_bytes > 0 and size > max_bytes:
            return None
        try:
            raw = path.read_bytes()
        except OSError:
            return None
        if b"\x00" in raw:
            return None
        return raw.decode("utf-8", errors="replace")

    def _render(total: int, page_offset: int, blocks: list[str]) -> str:
        shown = len(blocks)
        remaining = max(0, total - page_offset - shown)
        footer = ""
        if page_offset or remaining:
            footer = (
                f"[共 {total} 命中——本页 {shown} 条（offset={page_offset}）；"
                + (f"剩余 {remaining}；继续：offset={page_offset + shown}]"
                   if remaining else "已到末尾]"))
        body = "\n\n".join(blocks)
        return f"{body}\n\n{footer}" if footer else body

    def _recall(query: str, dir: str = "", max_hits: int | None = None,
                offset: int = 0) -> str:
        q = (query or "").strip()
        if not q:
            return "错误: query 参数为空"
        cap = int(resolve_limit(max_hits, lim.recall_max_hits))
        page_offset = max(0, int(offset or 0))
        base = memory_path / dir if dir else memory_path
        # dir 越界（../ 或绝对路径指向记忆库外）拒绝——realpath 包含性
        real_base = os.path.realpath(str(base))
        if real_base != real_mem and not real_base.startswith(real_mem + os.sep):
            return f"错误: dir 超出记忆目录（拒绝检索）: {dir}"
        if not base.is_dir():
            return f"目录不存在: {base}"
        terms = [t for t in q.lower().split() if t]
        matches: list[tuple[str, int, str, int]] = []
        for f in _walk_files(base):
            text = _read_text(f)
            if text is None:
                continue
            low = text.lower()
            hit_terms = [t for t in terms if t in low]
            if not hit_terms:
                continue
            idx = min(low.find(t) for t in hit_terms)
            try:
                rel = f.relative_to(memory_path).as_posix()
            except ValueError:
                rel = os.path.relpath(str(f), str(memory_path)).replace("\\", "/")
            matches.append((rel, len(hit_terms), text, idx))
        total = len(matches)
        if not total:
            return f"记忆库无匹配: {q}（可写入 {memory_path} 积累记忆）"
        if page_offset >= total and page_offset:
            return (f"offset={page_offset} 超出命中范围——共 {total} 命中；"
                    f"可用 offset<={max(total - 1, 0)}")
        matches.sort(key=lambda item: (-item[1], item[0]))
        page = matches[page_offset:page_offset + cap] if cap else matches[page_offset:]
        budget = int(lim.result_budget or 0)
        reserve = max(0, int(lim.recall_footer_reserve or 0))
        content_budget = max(0, budget - reserve) if budget > 0 else 0
        blocks: list[str] = []
        used = 0
        for rel, _matched, text, idx in page:
            line = text.count("\n", 0, idx) + 1
            half = lim.recall_snippet_chars // 2
            start = max(0, idx - half)
            end = min(len(text), start + lim.recall_snippet_chars)
            start = max(0, end - lim.recall_snippet_chars)
            snippet = text[start:end].strip()
            if start > 0:
                snippet = "…" + snippet
            if end < len(text):
                snippet += " …"
            block = f"[{rel}:{line}] {snippet}"
            extra = len(block) + (2 if blocks else 0)
            if content_budget and used + extra > content_budget:
                break
            blocks.append(block)
            used += extra
        if not blocks:
            if budget > 0:
                return (f"[共 {total} 命中——本页未显示：结果预算不足"
                        f"（{budget} 字符）；请增大结果预算或减小 snippet_chars]")
            return f"共 {total} 命中——本页为空"
        output = _render(total, page_offset, blocks)
        # 页脚保底的安全网：预算内仍超限 ⇒ 继续裁条目（页脚/续查信息保留）
        while budget > 0 and len(output) > budget and len(blocks) > 1:
            blocks.pop()
            output = _render(total, page_offset, blocks)
        if budget > 0 and len(output) > budget:
            return (f"[共 {total} 命中——本页未显示：结果预算不足"
                    f"（{budget} 字符）；请增大结果预算或减小 snippet_chars]")
        return output

    registry.add(
        name="recall",
        description=(
            "检索记忆目录中的历史记录——关键词匹配（空格分词，任一命中）"
            "返回命中片段与总数页脚；片段带路径与行号；"
            "用于跨会话回顾决策/约定/教训"
        ),
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string",
                          "description": "检索关键词（空格分词，任一命中）"},
                "dir": {"type": "string",
                        "description": "子目录（project/timeline/YYYY-MM-DD；缺省全目录）"},
                "max_hits": {"type": "integer",
                             "description": "命中条数上限（缺省 [tools.recall].max_hits；0=不限）"},
                "offset": {"type": "integer",
                           "description": "命中起始序号（0-based；默认 0；满页时用页脚 offset 继续）"},
            },
            "required": ["query"],
        },
        fn=_recall,
        read_only=True,
        risk_level="low",
        path_args=(),
    )
