"""记忆检索共享底座（`memory` / `memory_docs` 共用）。

设计（PLAN-000526 / OUT-000891）
--------------------------------
- 单一检索实现：查询校验、BM25 索引（复用 `_bm25.py`，含 ASCII+CJK 分词与
  相对分数下限）、limit 归一、命中片段、结果格式与总数页脚全部在此；
- 两个工具只负责各自的数据源（record 条目 / Markdown 文档块）与 scope 语义，
  不各自实现检索/评分/分页/限额/结果格式；
- 无 IO / 无状态：调用方给 `{key: text}`，本模块只负责检索与渲染；
- 纯标准库，不 import 产品层，不拼路径。
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

from deeparche.builtin._bm25 import BM25Index, Hit, tokenize
from deeparche.builtin.limits import resolve_limit

__all__ = [
    "SearchCandidate",
    "SearchOutcome",
    "ResultEntry",
    "require_query",
    "make_snippet",
    "snippet_truncated",
    "truncation_hint",
    "search_texts",
    "render_hit",
    "render_results",
    "render_list_results",
]

#: 单字 CJK 查询（与 `_bm25._CJK_RUN` 同字符集：扩展 A + 统一表意 + 兼容表意）。
_SINGLE_CJK_RE = re.compile(r"^[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]$")

#: 摘要被裁时的统一显式标记 + read 提示（locator=memory id / docs path）。
_TRUNCATION_HINT = "[摘要已截断；用 read {locator} 查看全文]"


@dataclass(frozen=True)
class SearchCandidate:
    """一条已截断（limit 之后）的检索候选。"""

    key: str
    score: float
    snippet: str
    truncated: bool = False


@dataclass(frozen=True)
class SearchOutcome:
    """一次检索的完整结果（total 为本页之前的总命中数）。"""

    query: str
    total: int
    candidates: tuple[SearchCandidate, ...]
    terms: tuple[str, ...]


@dataclass(frozen=True)
class ResultEntry:
    """最终展示给模型的一条结果（两工具共用同一格式）。"""

    scope: str
    locator: str
    score: float
    snippet: str
    line: int | None = None
    meta: str = ""
    truncated: bool = False


def require_query(query: object) -> str:
    """校验并归一 search query；空/空白 ⇒ ValueError（可见错误）。"""
    text = str(query or "").strip()
    if not text:
        raise ValueError("search 需要 query 参数")
    return text


def make_snippet(text: str, terms: Sequence[str], max_chars: int) -> str:
    """取命中窗口片段（命中词最早位置居中；带省略标记；<=0 返回空）。"""
    if max_chars <= 0 or not text:
        return ""
    low = text.lower()
    found = [low.find(term) for term in terms if term]
    found = [pos for pos in found if pos != -1]
    idx = min(found) if found else -1
    if len(text) <= max_chars:
        return text
    if idx < 0:
        idx = 0
    half = max_chars // 2
    start = max(0, idx - half)
    end = min(len(text), start + max_chars)
    start = max(0, end - max_chars)
    snippet = text[start:end]
    if start > 0:
        snippet = "…" + snippet
    if end < len(text):
        snippet += "…"
    return snippet


def snippet_truncated(text: str, max_chars: int) -> bool:
    """与 `make_snippet` 同口径：非空文本超预算（含预算<=0）即被截断。"""
    if not text:
        return False
    return max_chars <= 0 or len(text) > max_chars


def truncation_hint(locator: str) -> str:
    """摘要被截断时的统一显式标记 + read 提示。"""
    return _TRUNCATION_HINT.format(locator=locator)


def _single_cjk_hits(docs: Mapping[str, str], query: str) -> list[Hit]:
    """单字 CJK 查询的有界确定性 substring fallback。

    仅在 `_bm25.py` 多字/ASCII 路径之外使用：在可见 docs 文本中查找该字符，
    按出现次数降序、文本长度升序、稳定 key 升序排序；score=出现次数（>0）。
    """
    found: list[tuple[str, int, int]] = []
    for key, raw in docs.items():
        text = str(raw or "")
        count = text.count(query)
        if count > 0:
            found.append((str(key), count, len(text)))
    found.sort(key=lambda item: (-item[1], item[2], item[0]))
    return [Hit(key=key, score=float(count))
            for key, count, _length in found]


def search_texts(
    docs: Mapping[str, str],
    query: object,
    *,
    limit: int | None,
    default_limit: int,
    snippet_chars: int,
) -> SearchOutcome:
    """对 `{key: text}` 执行统一检索 + limit 截断 + 片段生成。

    多字中文/ASCII 仍走原 `_bm25.BM25Index`；仅 strip 后为单个 CJK 字符时
    走有界确定性 substring fallback（不改变多字 BM25 索引/评分/排序）。
    """
    q = require_query(query)
    terms = tuple(tokenize(q))
    if not docs:
        return SearchOutcome(q, 0, (), terms)
    if _SINGLE_CJK_RE.fullmatch(q):
        hits = _single_cjk_hits(docs, q)
    else:
        index = BM25Index(dict(docs))
        hits = index.search(q)
    if not hits:
        return SearchOutcome(q, 0, (), terms)
    cap = int(resolve_limit(limit, default_limit))
    page = hits[:cap] if cap else hits
    max_chars = int(snippet_chars)
    candidates: list[SearchCandidate] = []
    for hit in page:
        text = str(docs.get(hit.key) or "")
        candidates.append(SearchCandidate(
            key=hit.key,
            score=hit.score,
            snippet=make_snippet(text, terms, max_chars),
            truncated=snippet_truncated(text, max_chars),
        ))
    return SearchOutcome(q, len(hits), tuple(candidates), terms)


def render_hit(entry: ResultEntry) -> str:
    """单条结果的统一展示块（scope/locator/score/snippet）。"""
    locator = (entry.locator if entry.line is None
               else f"{entry.locator}:{entry.line}")
    head = f"[scope={entry.scope}] {locator} score={entry.score:.3f}"
    if entry.meta:
        head += " " + entry.meta
    if entry.snippet:
        head += "\n  " + entry.snippet.replace("\n", "\n  ")
    if entry.truncated:
        head += "\n  " + truncation_hint(entry.locator)
    return head


def _budget_error(total: int, label: str, budget: int) -> str:
    return (f"[共 {total} 条{label}——本页未显示：结果预算不足"
            f"（{budget} 字符）；请增大结果预算或减小 snippet_chars]")


def _fit_blocks(blocks: Sequence[str], *, total: int, label: str,
                budget: int, footer_reserve: int,
                footer_fn: Callable[[int, bool], str]) -> str:
    """统一块渲染 + 工具级预算/页脚保护（search/list 共用）。

    budget > 0：content_budget=max(0, budget-max(0, footer_reserve))；按序
    加入块直到预算用尽；因预算裁块时保留/更新页脚（total/已显示/裁剪提示），
    页脚保底（安全网继续裁块直到输出 <= budget）；极端/无块可显示返回可见
    “结果预算不足”错误（含 total/budget），不依赖 core 尾部截断。
    budget <= 0：无工具级预算保护，保持原输出行为（页脚由 footer_fn 决定）。
    """
    total = int(total)
    budget = int(budget or 0)
    reserve = max(0, int(footer_reserve or 0))
    if budget > 0:
        if not blocks:
            if total <= 0:
                return ""
            return _budget_error(total, label, budget)
        content_budget = max(0, budget - reserve)
        kept: list[str] = []
        used = 0
        for block in blocks:
            extra = len(block) + (2 if kept else 0)
            if used + extra > content_budget:
                break
            kept.append(block)
            used += extra
        if not kept:
            return _budget_error(total, label, budget)
        clipped = len(kept) < len(blocks)
        output = "\n\n".join(kept) + footer_fn(len(kept), clipped)
        while len(output) > budget and len(kept) > 1:
            kept.pop()
            clipped = True
            output = "\n\n".join(kept) + footer_fn(len(kept), clipped)
        if len(output) > budget:
            return _budget_error(total, label, budget)
        return output
    text = "\n\n".join(blocks)
    text += footer_fn(len(blocks), False)
    return text


def render_results(entries: Sequence[ResultEntry], *, total: int,
                   label: str, budget: int = 0,
                   footer_reserve: int = 0) -> str:
    """统一结果页：命中块 + （有截断时）总数页脚（工具级预算保护在此）。

    budget > 0：按共享预算保护裁条并保留页脚；无条目/极端超预算返回可见
    “结果预算不足”错误（含 total/budget），不依赖 core 尾部截断。
    budget <= 0：无工具级预算保护，保持原输出行为（total==shown 不强制页脚）。
    """
    blocks = [render_hit(entry) for entry in entries]
    total = int(total)

    def _footer(shown: int, clipped: bool) -> str:
        if total <= shown:
            return ""
        hint = "已按结果预算裁剪；" if clipped else ""
        return (f"\n\n[共 {total} 条{label}——已显示 {shown} 条；"
                f"{hint}limit=0 显示全部]")

    return _fit_blocks(blocks, total=total, label=label, budget=budget,
                       footer_reserve=footer_reserve, footer_fn=_footer)


def render_list_results(blocks: Sequence[str], *, total: int, offset: int,
                        label: str, budget: int = 0,
                        footer_reserve: int = 0) -> str:
    """list 预览块渲染 + 分页页脚（与 search 共用预算/页脚保护）。

    页脚显式给出 total / 已显示 / has_more / next_offset（预算裁剪后按实际
    已显示数计算 next_offset）；预算保护/极端预算错误与 `render_results` 同源。
    """
    total = int(total)
    offset = int(offset)

    def _footer(shown: int, clipped: bool) -> str:
        next_offset = offset + shown
        has_more = next_offset < total
        clipped_hint = "已按结果预算裁剪；" if clipped else ""
        if has_more:
            more = (f"has_more=true；next_offset={next_offset}"
                    f"（offset={next_offset} 继续）")
        else:
            more = "has_more=false；next_offset=无（已达末尾）"
        return (f"\n\n[共 {total} 条{label}——已显示 {shown} 条"
                f"（offset={offset} 起）；{clipped_hint}{more}；"
                f"limit=0 显示全部]")

    return _fit_blocks([str(block) for block in blocks], total=total,
                       label=label, budget=budget,
                       footer_reserve=footer_reserve, footer_fn=_footer)
