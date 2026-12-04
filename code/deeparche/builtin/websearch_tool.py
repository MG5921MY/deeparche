"""
web_search 工具（0.44.0）。

本地/自托管搜索入口：
- 工具名固定 `web_search`；模型只传 query/max_results；
- provider 由装配配置决定，模型不可传 base_url/API key/headers；
- 唯一内置 provider：SearXNG JSON API（localhost/私网必须显式配置）；
- 无 provider 不注册；provider 不可达 → 明确错误，不回退、不伪造；
- 不自动 fetch 搜索结果；正文由显式 webfetch 负责；
- 结果归一化/去重/数量/字符预算；取消沿用 core active cancellables。
"""

from __future__ import annotations

import json
import socket
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Protocol

from deeparche.builtin.limits import ToolLimits
from deeparche.builtin.output_store import store_preview
from deeparche.core.tools import ToolRegistry, get_active_cancellables


class SearchError(Exception):
    """provider 错误基类（工具层映射为稳定 web_search/* 前缀）。"""

    code = "provider"


class SearchHTTPError(SearchError):
    code = "http"


class SearchParseError(SearchError):
    code = "parse"


class SearchTimeout(SearchError):
    code = "timeout"


class SearchCancelled(SearchError):
    code = "cancelled"


@dataclass(frozen=True)
class SearchHit:
    title: str
    url: str
    snippet: str
    source: str = ""


class SearchProvider(Protocol):
    name: str

    def search(self, query: str, max_results: int,
               timeout_s: float) -> list[SearchHit]:
        ...


def _safe_result_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(url)
    except Exception:
        return False
    return (parsed.scheme in ("http", "https")
            and bool(parsed.hostname)
            and parsed.username is None
            and parsed.password is None)


class SearxngProvider:
    """SearXNG JSON provider（显式 endpoint；不接付费 API）。"""

    name = "searxng"

    def __init__(self, base_url: str, *, max_bytes: int = 1024 * 1024,
                 user_agent: str = "deeparche-websearch/1.0") -> None:
        base = str(base_url or "").strip().rstrip("/")
        parsed = urllib.parse.urlparse(base)
        if parsed.scheme not in ("http", "https"):
            raise ValueError("SearXNG URL 必须使用 http/https")
        if not parsed.hostname:
            raise ValueError("SearXNG URL 缺少主机名")
        if parsed.username is not None or parsed.password is not None:
            raise ValueError("SearXNG URL 不得包含 userinfo")
        self.base_url = base
        self.max_bytes = max(1, int(max_bytes))
        self.user_agent = user_agent

    def search(self, query: str, max_results: int,
               timeout_s: float) -> list[SearchHit]:
        params = urllib.parse.urlencode({
            "q": query, "format": "json", "pageno": 1,
        })
        url = f"{self.base_url}/search?{params}"
        req = urllib.request.Request(url, headers={
            "User-Agent": self.user_agent,
            "Accept": "application/json",
            "Accept-Encoding": "identity",
        })
        holder: dict = {}
        cancelled = False

        def _interrupt() -> None:
            nonlocal cancelled
            cancelled = True
            resp = holder.get("resp")
            if resp is not None:
                try:
                    resp.close()
                except Exception:
                    pass

        reg = get_active_cancellables()
        if reg is not None:
            reg.add(_interrupt)
        try:
            try:
                with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                    holder["resp"] = resp
                    raw = resp.read(self.max_bytes + 1)
            except urllib.error.HTTPError as exc:
                raise SearchHTTPError(f"HTTP {exc.code}") from exc
            except (socket.timeout, TimeoutError) as exc:
                if cancelled:
                    raise SearchCancelled("搜索已取消") from exc
                raise SearchTimeout("搜索请求超时") from exc
            except urllib.error.URLError as exc:
                if cancelled:
                    raise SearchCancelled("搜索已取消") from exc
                reason = getattr(exc, "reason", exc)
                if isinstance(reason, (socket.timeout, TimeoutError)):
                    raise SearchTimeout("搜索请求超时") from exc
                raise SearchError(f"provider 不可达: {reason}") from exc
            except Exception as exc:
                if cancelled:
                    raise SearchCancelled("搜索已取消") from exc
                raise SearchError(f"provider 请求失败: {exc}") from exc
        finally:
            if reg is not None:
                reg.discard(_interrupt)
        if cancelled:
            raise SearchCancelled("搜索已取消")
        if len(raw) > self.max_bytes:
            raise SearchParseError(
                f"provider 响应超过 {self.max_bytes} 字节预算")
        try:
            payload = json.loads(raw.decode("utf-8", errors="replace"))
        except Exception as exc:
            raise SearchParseError("provider 返回的 JSON 无法解析") from exc
        results = payload.get("results") if isinstance(payload, dict) else None
        if not isinstance(results, list):
            raise SearchParseError("provider JSON 缺少 results 数组")
        hits: list[SearchHit] = []
        seen: set[str] = set()
        for item in results:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "").strip()
            result_url = str(item.get("url") or "").strip()
            snippet = str(item.get("content") or item.get("snippet") or "").strip()
            source = item.get("engine") or item.get("engines") or self.name
            if isinstance(source, (list, tuple)):
                source = ",".join(str(x) for x in source)
            source = str(source or self.name).strip()
            if not result_url or not _safe_result_url(result_url):
                continue
            if not title and not snippet:
                continue
            key = result_url.lower()
            if key in seen:
                continue
            seen.add(key)
            hits.append(SearchHit(title=title or result_url, url=result_url,
                                  snippet=snippet, source=source))
            if len(hits) >= max_results:
                break
        return hits


def _format_hits(provider: str, hits: list[SearchHit], *,
                 max_chars: int, snippet_chars: int) -> str:
    lines = [f"web_search: provider={provider} results={len(hits)}"]
    if not hits:
        lines.append("无搜索结果。")
        return "\n".join(lines)
    for i, hit in enumerate(hits, 1):
        snippet = hit.snippet.strip()
        if snippet_chars and len(snippet) > snippet_chars:
            snippet = snippet[:snippet_chars] + "..."
        block = [f"[{i}] {hit.title}", f"URL: {hit.url}"]
        if snippet:
            block.append(f"Snippet: {snippet}")
        if hit.source:
            block.append(f"Source: {hit.source}")
        lines.append("\n".join(block))
    text = "\n\n".join(lines)
    if max_chars and len(text) > max_chars:
        text = text[:max_chars] + "\n... [truncated: web_search max_chars]"
    return text


def register_web_search_tool(registry: ToolRegistry, provider: SearchProvider | None,
                             *, work_dir: str | None = None,
                             dump_dir: str | None = None,
                             limits: ToolLimits | None = None) -> None:
    """注册 web_search；provider=None 时**不注册**（默认无搜索能力）。"""
    if provider is None:
        return
    lim = limits or ToolLimits()

    def web_search(query: str, max_results: int | None = None) -> str:
        q = str(query or "").strip()
        if not q:
            return "错误[web_search/provider] query 不能为空"
        if len(q) > 500:
            return "错误[web_search/provider] query 超过 500 字符"
        try:
            n = (int(max_results) if max_results is not None
                 else int(lim.websearch_max_results))
        except (TypeError, ValueError):
            n = int(lim.websearch_max_results)
        n = max(1, min(10, n))
        try:
            hits = provider.search(q, n, float(lim.websearch_timeout_s))
        except SearchError as exc:
            code = getattr(exc, "code", "provider")
            return f"错误[web_search/{code}] {exc}"
        except Exception as exc:
            return f"错误[web_search/provider] {exc}"
        hits = hits[:n]
        text = _format_hits(
            provider.name, hits,
            max_chars=int(lim.websearch_max_chars),
            snippet_chars=int(lim.websearch_snippet_chars))
        return store_preview(text, "web_search", dump_dir,
                             lim.result_budget, work_dir)

    registry.add(
        name="web_search",
        description=(
            "本地/自托管 web 搜索（provider 由配置决定；默认无 provider 时不注册）。"
            "只返回标题/URL/摘要；不自动抓取结果正文；需要正文请显式调用 webfetch。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string", "maxLength": 500},
                "max_results": {"type": "integer", "minimum": 1,
                                "maximum": 10,
                                "default": min(10, max(1, int(
                                    lim.websearch_max_results)))},
            },
            "required": ["query"],
        },
        fn=web_search,
        read_only=True,
        network_access=True,
        risk_level="medium",
        path_args=(),
    )
