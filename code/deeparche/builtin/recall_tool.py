"""
recall 工具——记忆目录显式检索（对齐 opencode recall / kilo recall 语义）。

设计（2026-09-13 工具默认与信息可见性批次）：
- 检索记忆目录下的记忆文件（两级结构：project/ 与 timeline/）
- 关键词匹配（大小写不敏感子串；支持空格分词——任一命中即算）
- 返回前 max_hits 条命中片段（默认 10；0=不限）+ **总数页脚**
  （不再静默截断：未显示的命中数可见，可提高 max_hits）
- 片段截断带可见省略标记（= `ToolLimits.recall_snippet_chars`）
- 只读工具（read_only=True）——安全零风险；缓存零影响（工具调用同现有路径）

职责：builtin 薄封装（schema + 实现本地化）；装配方传入记忆目录注册。
"""

from __future__ import annotations

import os
from pathlib import Path

from deeparche.core.tools import ToolRegistry
from deeparche.builtin.limits import ToolLimits, resolve_limit

# 二进制/隐藏跳过（命中/片段默认值单源至 builtin/limits.py）
SKIP_EXT = {".git", ".pyc"}


def register_recall_tool(registry: ToolRegistry, memory_dir: str | Path, *,
                         limits: ToolLimits | None = None) -> None:
    """注册 recall 工具（模型可见——记忆检索）。

    Args:
        registry: 目标工具注册表
        memory_dir: 记忆目录（由装配方传入）
        limits: 工具默认值（None = ToolLimits() 单源默认）

    工具参数：
        query: 检索关键词（空格分词，任一命中）
        dir: 可选子目录（project / timeline/YYYY-MM-DD；缺省全目录）
        max_hits: 命中条数上限（默认 10；0=不限）

    返回：
        命中片段文本（含总数页脚；无命中返回明确提示）
    """
    memory_path = Path(memory_dir)
    lim = limits or ToolLimits()

    def _walk_files(base: Path) -> list[Path]:
        """递归收集可检索文件（跳过隐藏/二进制扩展）。"""
        if not base.is_dir():
            return []
        files: list[Path] = []
        for root, _dirs, names in os.walk(base):
            for name in names:
                if name.startswith("."):
                    continue
                if Path(name).suffix in SKIP_EXT:
                    continue
                files.append(Path(root) / name)
        return sorted(files)

    def _recall(query: str, dir: str = "", max_hits: int | None = None,
                offset: int = 0) -> str:
        q = (query or "").strip()
        if not q:
            return "错误: query 参数为空"
        cap = int(resolve_limit(max_hits, lim.recall_max_hits))
        # 2026-11-13（OUT-000233）：命中排序稳定（_walk_files sorted）——
        # 先计数、后跳过 offset；max_hits 作为页大小，total 页脚保留。
        page_offset = max(0, int(offset or 0))
        # 目标目录（缺省 = 记忆根目录）
        base = memory_path / dir if dir else memory_path
        # 路径约束（2026-08-13 生产就绪）：dir 越界（../ 或绝对路径指向
        # 记忆库外）拒绝——对齐 file_glob 的 realpath 包含性模式。
        real_base = os.path.realpath(str(base))
        real_mem = os.path.realpath(str(memory_path))
        if real_base != real_mem and not real_base.startswith(real_mem + os.sep):
            return f"错误: dir 超出记忆目录（拒绝检索）: {dir}"
        if not base.is_dir():
            return f"目录不存在: {base}"
        # 分词（空格）——任一 term 命中即算
        terms = [t for t in q.lower().split() if t]
        hits: list[str] = []
        total = 0
        for f in _walk_files(base):
            try:
                text = f.read_text(encoding="utf-8", errors="replace")
            except Exception:
                continue  # 有意静默：单个记忆文件不可读——跳过（检索降级而非失败）
            low = text.lower()
            if any(t in low for t in terms):
                total += 1
                if total <= page_offset:
                    continue  # 跳过本页之前的命中（仍继续计数）
                if cap and total > page_offset + cap:
                    continue  # 超出本页——计数继续（total 页脚需要）
                # 定位首个命中位置并截取片段（上下文前后各半）
                idx = low.find(terms[0]) if terms else 0
                if idx == -1:
                    idx = 0
                half = lim.recall_snippet_chars // 2
                start = max(0, idx - half)
                snippet = text[start:start + lim.recall_snippet_chars].strip()
                if len(text) > lim.recall_snippet_chars:
                    snippet += " …"
                hits.append(f"[{f.relative_to(memory_path)}] {snippet}")
        if not hits:
            if total:
                return (f"offset={page_offset} 超出命中范围——共 {total} 命中；"
                        f"可用 offset<={max(total - 1, 0)}")
            return f"记忆库无匹配: {q}（可写入 {memory_path} 积累记忆）"
        output = "\n\n".join(hits)
        shown = len(hits)
        remaining = max(0, total - page_offset - shown)
        if remaining or page_offset:
            output += (f"\n\n[共 {total} 命中——本页 {shown} 条"
                       f"（offset={page_offset}）；"
                       + (f"剩余 {remaining}；继续：offset={page_offset + shown}"
                          if remaining else "已到末尾")
                       + "]")
        return output

    registry.add(
        name="recall",
        description=(
            "检索长期记忆目录中的历史记录——"
            "关键词匹配返回命中片段（默认上限 "
            f"{lim.recall_max_hits} 条；max_hits=0 不限；含总数页脚）；"
            "用于跨会话回顾决策/约定/教训"
        ),
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "检索关键词（空格分词，任一命中）"},
                "dir": {"type": "string", "description": "子目录（project/timeline/YYYY-MM-DD；缺省全目录）"},
                "max_hits": {"type": "integer",
                             "description": f"命中条数上限（默认 {lim.recall_max_hits}；0=不限）"},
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
