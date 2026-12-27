"""
webfetch 工具——URL 抓取（对齐 kilo webfetch.ts：简单文本提取）。

0.44.0 完整升级：HTTP 方法/headers/body/auth、格式、元数据与完整错误分类。

能力：
- GET / HEAD / POST / PUT / PATCH / DELETE；
- 自定义 headers / body / API-key header；
- 逐跳 redirect SSRF 校验（默认最多 3 跳；非 GET/HEAD 不跟随）；
- content-type / charset / gzip；text / markdown / raw；
- 状态码 / 最终 URL / title / content-type 元数据；
- timeout / max_bytes / max_chars / 取消 / 结果落盘；
- 429/5xx 仅对 GET 做**可选**单次重试（retry=True），POST 等永不重试；
- 不托管 cookie/session/OAuth；不打印/回显 Authorization/API key。

职责：builtin 薄封装；core 零改动。
"""

from __future__ import annotations

import codecs
import html
import ipaddress
import re
import socket
import urllib.error
import urllib.request
import warnings
import zlib
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any, Iterable
from urllib.parse import urljoin, urlparse

from deeparche.core.tools import ToolRegistry
from deeparche.builtin.limits import ToolLimits, resolve_limit
from deeparche.builtin.output_store import store_preview

# SSRF 拒绝网段（保留 0.43.1 语义；实际判定同时看 is_global/private 等）
_SSRF_BLOCKED_NETWORKS = (
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
)

_READ_METHODS = ("GET", "HEAD")
_MUTATE_METHODS = ("POST", "PUT", "PATCH", "DELETE")
_ALLOWED_METHODS = _READ_METHODS + _MUTATE_METHODS
_FORMATS = ("text", "markdown", "raw")
_RETRY_STATUS = frozenset({429, 500, 502, 503, 504})
_SAFE_REDIRECT_HEADERS = frozenset({
    "user-agent", "accept", "accept-encoding", "accept-language",
})
_RESTRICTED_HEADERS = frozenset({
    "host", "content-length", "transfer-encoding", "connection",
    "proxy-authorization", "te", "trailer", "upgrade",
})
_MAX_HEADER_COUNT = 32
_MAX_HEADER_VALUE = 8 * 1024
_MAX_HEADER_TOTAL = 32 * 1024
_MAX_BODY_BYTES = 2 * 1024 * 1024

MAX_WEBFETCH_REDIRECTS = ToolLimits().webfetch_max_redirects
_MAX_REDIRECTS_LIMIT = 10

_HOSTNAME_LABEL_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_ENTRY_FORBIDDEN_CHARS = ("\\", "@", "?", "#", "[", "]", "%")


@dataclass(frozen=True)
class _SSRFPolicy:
    """webfetch SSRF 目的地策略（enabled=False 完全关闭 DNS/IP 预检）。"""

    enabled: bool
    trusted_host_exact: frozenset[str]
    trusted_host_suffixes: tuple[str, ...]
    trusted_networks: tuple[Any, ...]


def _normalize_hostname(text: object) -> str | None:
    """条目/URL host 同规归一：小写、去尾点、IDNA→ASCII/punycode。"""
    if not isinstance(text, str) or not text:
        return None
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F
           for ch in text):
        return None
    host = text.lower()
    if host.endswith("."):
        host = host[:-1]
    if not host:
        return None
    try:
        host = host.encode("idna").decode("ascii").lower()
    except UnicodeError:
        return None
    if len(host) > 253:
        return None
    if any(not _HOSTNAME_LABEL_RE.fullmatch(label)
           for label in host.split(".")):
        return None
    return host


def _normalize_url_host(host: str) -> str:
    """URL host 归一（与名单条目同规；不做条目级合法性拒绝）。"""
    text = (host or "").lower()
    if text.endswith("."):
        text = text[:-1]
    if not text:
        return ""
    try:
        return text.encode("idna").decode("ascii").lower()
    except UnicodeError:
        return text


def _normalize_network(network: Any) -> Any:
    """IPv4-mapped IPv6 网段归一为 IPv4 网段。"""
    if isinstance(network, ipaddress.IPv6Network):
        mapped = network.network_address.ipv4_mapped
        if mapped is not None and network.prefixlen >= 96:
            return ipaddress.IPv4Network(
                (mapped, network.prefixlen - 96), strict=False)
    return network


def _parse_trusted_entry(entry: object) -> tuple[str, Any] | None:
    """解析名单条目：主机名精确 / *.suffix / 字面 IP / CIDR；非法返回 None。"""
    if not isinstance(entry, str) or not entry:
        return None
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F
           for ch in entry):
        return None
    if "://" in entry or any(ch in entry for ch in _ENTRY_FORBIDDEN_CHARS):
        return None
    if entry == "*":
        return None
    if entry.startswith("*."):
        suffix = _normalize_hostname(entry[2:])
        if suffix is None:
            return None
        return "suffix", f".{suffix}"
    if "*" in entry:
        return None
    if "/" in entry:
        try:
            network = ipaddress.ip_network(entry, strict=False)
        except ValueError:
            return None
        return "network", _normalize_network(network)
    try:
        network = ipaddress.ip_network(entry, strict=False)
    except ValueError:
        pass
    else:
        return "network", _normalize_network(network)
    if ":" in entry:
        return None
    host = _normalize_hostname(entry)
    if host is None:
        return None
    return "exact", host


def _compile_ssrf_policy(
        enabled: bool,
        allowed_private_hosts: Iterable[str] | str | None,
) -> _SSRFPolicy:
    """编译信任名单（非法条目 RuntimeWarning 告警并丢弃——fail-closed）。"""
    active = bool(enabled)
    if not active:
        return _SSRFPolicy(enabled=active, trusted_host_exact=frozenset(),
                           trusted_host_suffixes=(), trusted_networks=())
    if isinstance(allowed_private_hosts, str):
        entries: tuple[Any, ...] = (allowed_private_hosts,)
    elif allowed_private_hosts is None:
        entries = ()
    else:
        entries = tuple(allowed_private_hosts)
    exact: set[str] = set()
    suffixes: list[str] = []
    networks: list[Any] = []
    for entry in entries:
        parsed = _parse_trusted_entry(entry)
        if parsed is None:
            warnings.warn(
                f"webfetch SSRF 信任名单条目非法，已忽略: {entry!r}",
                RuntimeWarning, stacklevel=2)
            continue
        kind, value = parsed
        if kind == "exact":
            exact.add(value)
        elif kind == "suffix":
            if value not in suffixes:
                suffixes.append(value)
        elif not any(value == net for net in networks):
            networks.append(value)
    return _SSRFPolicy(enabled=active,
                       trusted_host_exact=frozenset(exact),
                       trusted_host_suffixes=tuple(suffixes),
                       trusted_networks=tuple(networks))


_DEFAULT_SSRF_POLICY = _compile_ssrf_policy(
    ToolLimits().webfetch_block_private_addresses,
    ToolLimits().webfetch_allowed_private_hosts)


def _hostname_trusted(normalized_host: str, policy: _SSRFPolicy) -> bool:
    if not normalized_host:
        return False
    if normalized_host in policy.trusted_host_exact:
        return True
    return any(normalized_host.endswith(suffix)
               for suffix in policy.trusted_host_suffixes)


def _ip_trusted(ip: Any, policy: _SSRFPolicy) -> bool:
    return any(ip in network for network in policy.trusted_networks)


def _ssrf_check(parsed, *, policy: _SSRFPolicy | None = None) -> str | None:
    """DNS 解析后按 IP 判定内网/回环/元数据/保留地址（fail-closed）。"""
    active = policy if policy is not None else _DEFAULT_SSRF_POLICY
    host = parsed.hostname or ""
    if not host:
        return "错误[webfetch/ssrf] URL 缺少主机名"
    if not active.enabled:
        return None
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as exc:
        return f"错误[webfetch/ssrf] 主机名解析失败（{host}——拒绝请求）: {exc}"
    if not infos:
        return (f"错误[webfetch/ssrf] 主机名解析失败"
                f"（{host}——拒绝请求）: 无解析记录")
    host_exempt = _hostname_trusted(_normalize_url_host(host), active)
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            return (f"错误[webfetch/ssrf] 主机名解析失败"
                    f"（{host}——拒绝请求）: 地址记录无效")
        # IPv4-mapped IPv6（::ffff:10.0.0.1）先还原为 IPv4。
        if (isinstance(ip, ipaddress.IPv6Address)
                and ip.ipv4_mapped is not None):
            ip = ip.ipv4_mapped
        blocked = any(ip in net for net in _SSRF_BLOCKED_NETWORKS)
        if (blocked or not ip.is_global or ip.is_private or ip.is_loopback
                or ip.is_link_local or ip.is_reserved or ip.is_multicast
                or ip.is_unspecified):
            if host_exempt or _ip_trusted(ip, active):
                continue
            return (f"错误[webfetch/ssrf] 拒绝访问内网/保留地址"
                    f"（{host} → {ip}——SSRF 防护）")
    return None


def _validate_fetch_url(
        url: str, *, policy: _SSRFPolicy | None = None,
) -> tuple[object | None, str | None]:
    """校验抓取/重定向 URL：scheme、userinfo、SSRF。"""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        if not url.strip():
            return None, "错误[webfetch/ssrf] URL 不能为空"
        if not parsed.scheme:
            return None, "错误[webfetch/ssrf] URL 缺少协议（仅支持 http/https）"
        return None, (f"错误[webfetch/ssrf] 不支持的协议 {parsed.scheme}"
                      f"（仅支持 http/https）")
    if parsed.username is not None or parsed.password is not None:
        return None, "错误[webfetch/ssrf] URL 不得包含 userinfo（用户名/密码）"
    block_reason = _ssrf_check(parsed, policy=policy)
    if block_reason:
        return None, block_reason
    return parsed, None


class _RedirectBlocked(ValueError):
    """重定向目标/方法被安全策略拒绝（由 _fetch 转为可见错误）。"""


def _origin(url: str) -> tuple[str, str]:
    parsed = urlparse(url)
    return (parsed.scheme.lower(), (parsed.netloc or "").lower())


def _keep_safe_headers_only(req: urllib.request.Request) -> None:
    """跨 origin 重定向只保留安全默认头，避免 Authorization/API key 泄漏。"""
    for attr in ("headers", "unredirected_hdrs"):
        store = getattr(req, attr, None)
        if not isinstance(store, dict):
            continue
        setattr(req, attr, {
            k: v for k, v in store.items() if k.lower() in _SAFE_REDIRECT_HEADERS
        })


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """逐跳校验的 HTTP redirect handler（0.44.0）。"""

    def __init__(self, max_redirects: int = MAX_WEBFETCH_REDIRECTS,
                 follow_redirects: bool = True,
                 policy: _SSRFPolicy | None = None) -> None:
        super().__init__()
        self.max_redirects = max(0, min(_MAX_REDIRECTS_LIMIT,
                                        int(max_redirects)))
        self.follow_redirects = bool(follow_redirects)
        self.policy = policy
        self.redirect_count = 0

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not self.follow_redirects:
            raise _RedirectBlocked(
                f"错误[webfetch/redirect] HTTP {code}：非 GET/HEAD 不跟随重定向")
        self.redirect_count += 1
        if self.redirect_count > self.max_redirects:
            raise _RedirectBlocked(
                f"错误[webfetch/redirect] 超过 {self.max_redirects} 跳")
        target = urljoin(req.full_url, str(newurl or ""))
        _parsed, error = _validate_fetch_url(target, policy=self.policy)
        if error:
            raise _RedirectBlocked(
                f"错误[webfetch/redirect] 目标被拒绝：{error}")
        new_req = super().redirect_request(req, fp, code, msg, headers, target)
        if new_req is not None and _origin(req.full_url) != _origin(target):
            _keep_safe_headers_only(new_req)
        return new_req


def _header_name_ok(name: str) -> bool:
    return bool(re.fullmatch(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+", name or ""))


def _prepare_headers(headers: dict[str, Any] | None,
                     *, body: bytes | None) -> tuple[dict[str, str], str | None]:
    if headers is None:
        headers = {}
    if not isinstance(headers, dict):
        return {}, "错误[webfetch/http] headers 必须是对象（名称→值映射）"
    if len(headers) > _MAX_HEADER_COUNT:
        return {}, f"错误[webfetch/http] headers 超过 {_MAX_HEADER_COUNT} 项"
    out: dict[str, str] = {
        "User-Agent": "deeparche-webfetch/1.0",
        "Accept": "*/*",
        "Accept-Encoding": "gzip",
    }
    total = sum(len(k) + len(str(v)) for k, v in headers.items())
    if total > _MAX_HEADER_TOTAL:
        return {}, "错误[webfetch/http] headers 总大小超限"
    for raw_name, raw_value in headers.items():
        name = str(raw_name)
        value = str(raw_value)
        if not _header_name_ok(name):
            return {}, f"错误[webfetch/http] 非法 header 名: {name!r}"
        if name.lower() in _RESTRICTED_HEADERS:
            return {}, f"错误[webfetch/http] 不允许设置 header: {name}"
        if "\r" in value or "\n" in value:
            return {}, f"错误[webfetch/http] header 值含换行: {name}"
        if len(value) > _MAX_HEADER_VALUE:
            return {}, f"错误[webfetch/http] header 值超限: {name}"
        out[name] = value
    if body is not None and not any(k.lower() == "content-type" for k in out):
        out["Content-Type"] = "text/plain; charset=utf-8"
    return out, None


def _is_textual(content_type: str, raw: bytes) -> bool:
    ct = (content_type or "").split(";", 1)[0].strip().lower()
    if not ct:
        return b"\x00" not in raw
    if ct.startswith("text/"):
        return True
    if ct in {
        "application/json", "application/xml", "application/xhtml+xml",
        "application/ld+json", "application/rss+xml", "application/atom+xml",
    }:
        return True
    if ct.endswith("+json") or ct.endswith("+xml"):
        return True
    return False


def _detect_charset(headers: Any, raw: bytes) -> str:
    charset = None
    try:
        charset = headers.get_content_charset()
    except Exception:
        charset = None
    if not charset:
        if raw.startswith(b"\xef\xbb\xbf"):
            charset = "utf-8-sig"
        elif raw.startswith((b"\xff\xfe", b"\xfe\xff")):
            charset = "utf-16"
        else:
            m = re.search(br"charset\s*=\s*[\"']?([A-Za-z0-9._-]+)",
                          raw[:4096], re.IGNORECASE)
            if m:
                charset = m.group(1).decode("ascii", errors="replace")
    if charset:
        try:
            codecs.lookup(charset)
            return charset
        except LookupError:
            pass
    return "utf-8"


def _decompress(raw: bytes, encoding: str,
                limit: int) -> tuple[bytes | None, str | None, bool]:
    enc = (encoding or "").strip().lower()
    if not enc or enc == "identity":
        return raw, None, False
    if enc != "gzip":
        return None, f"错误[webfetch/decode] 不支持的 Content-Encoding: {enc}", False
    try:
        obj = zlib.decompressobj(16 + zlib.MAX_WBITS)
        out = obj.decompress(raw, limit + 1)
        truncated = len(out) > limit
        if truncated:
            out = out[:limit]
        return out, None, truncated
    except zlib.error as exc:
        return None, f"错误[webfetch/decode] gzip 解压失败: {exc}", False


class _HTMLExtractor(HTMLParser):
    """stdlib HTML → 文本 / Markdown 子集（非完整渲染器）。"""

    _SKIP = frozenset({"script", "style", "noscript", "iframe", "object",
                       "embed", "head"})
    _BLOCK = frozenset({
        "p", "div", "section", "article", "header", "footer", "main",
        "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "li", "dl",
        "dt", "dd", "blockquote", "pre", "table", "tr", "td", "th",
        "br", "hr", "form", "fieldset",
    })

    def __init__(self, *, markdown: bool) -> None:
        super().__init__(convert_charrefs=True)
        self.markdown = markdown
        self.parts: list[str] = []
        self._skip_stack: list[str] = []
        self._lists: list[str] = []
        self._hrefs: list[str | None] = []
        self._pre = 0
        self._code_inline = 0
        self._strong = 0
        self._em = 0

    def _newline(self) -> None:
        if self.parts and not self.parts[-1].endswith("\n"):
            self.parts.append("\n")

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag in self._SKIP:
            self._skip_stack.append(tag)
            return
        if self._skip_stack:
            return
        if not self.markdown:
            if tag in self._BLOCK:
                self._newline()
            return
        if tag in {"h1", "h2", "h3", "h4", "h5", "h6"}:
            self._newline()
            self.parts.append("#" * int(tag[1]) + " ")
        elif tag in {"p", "div", "section", "article", "header", "footer",
                     "main", "blockquote"}:
            self._newline()
            if tag == "blockquote":
                self.parts.append("> ")
        elif tag == "br":
            self.parts.append("\n")
        elif tag in {"ul", "ol"}:
            self._newline()
            self._lists.append(tag)
        elif tag == "li":
            self._newline()
            prefix = "- " if (self._lists and self._lists[-1] == "ul") else "1. "
            self.parts.append(prefix)
        elif tag == "a":
            self._hrefs.append(dict(attrs).get("href"))
            if self._hrefs[-1]:
                self.parts.append("[")
        elif tag == "pre":
            self._newline()
            self.parts.append("```\n")
            self._pre += 1
        elif tag == "code" and not self._pre:
            self.parts.append("`")
            self._code_inline += 1
        elif tag in {"strong", "b"}:
            self.parts.append("**")
            self._strong += 1
        elif tag in {"em", "i"}:
            self.parts.append("*")
            self._em += 1

    def handle_startendtag(self, tag, attrs):
        if tag.lower() == "br":
            if self._skip_stack:
                return
            self._newline() if not self.markdown else self.parts.append("\n")
            return
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if self._skip_stack:
            if tag == self._skip_stack[-1]:
                self._skip_stack.pop()
            return
        if not self.markdown:
            if tag in self._BLOCK:
                self._newline()
            return
        if tag in {"h1", "h2", "h3", "h4", "h5", "h6"}:
            self._newline()
        elif tag in {"p", "div", "section", "article", "header", "footer",
                     "main", "blockquote"}:
            self._newline()
        elif tag in {"ul", "ol"}:
            self._newline()
            if self._lists:
                self._lists.pop()
        elif tag == "li":
            self._newline()
        elif tag == "a":
            href = self._hrefs.pop() if self._hrefs else None
            if href:
                self.parts.append(f"]({href})")
        elif tag == "pre":
            self._pre = max(0, self._pre - 1)
            self.parts.append("\n```\n")
        elif tag == "code" and not self._pre:
            self._code_inline = max(0, self._code_inline - 1)
            self.parts.append("`")
        elif tag in {"strong", "b"}:
            self._strong = max(0, self._strong - 1)
            self.parts.append("**")
        elif tag in {"em", "i"}:
            self._em = max(0, self._em - 1)
            self.parts.append("*")

    def handle_data(self, data):
        if self._skip_stack:
            return
        self.parts.append(data)

    def text(self) -> str:
        raw = "".join(self.parts)
        if self.markdown:
            raw = re.sub(r"[ \t]+", " ", raw)
            raw = re.sub(r"\n{3,}", "\n\n", raw)
            lines = [line.strip() for line in raw.splitlines()]
            return "\n".join(line for line in lines if line).strip()
        raw = re.sub(r"[ \t\r\f\v]+", " ", raw)
        raw = re.sub(r"\n{3,}", "\n\n", raw)
        lines = [line.strip() for line in raw.splitlines()]
        return "\n".join(line for line in lines if line).strip()


def _extract_title(text: str) -> str:
    m = re.search(r"(?is)<title[^>]*>(.*?)</title>", text)
    if not m:
        return ""
    title = html.unescape(re.sub(r"\s+", " ", m.group(1))).strip()
    return title[:200]


def _looks_html(content_type: str, text: str) -> bool:
    ct = (content_type or "").lower()
    return ("html" in ct
            or text.lstrip().lower().startswith(("<!doctype", "<html")))


def _metadata(status: int, final_url: str, content_type: str,
              charset: str, title: str, fmt: str) -> str:
    lines = [
        f"状态: {status}",
        f"最终 URL: {final_url}",
        f"Content-Type: {content_type or '未知'}",
        f"Charset: {charset or '未知'}",
        f"格式: {fmt}",
    ]
    if title:
        lines.append(f"标题: {title}")
    return "\n".join(lines)


def _render_response(resp: Any, requested_url: str, *, method: str,
                     fmt: str, max_bytes: int, max_chars: int) -> str:
    status = int(getattr(resp, "status", getattr(resp, "code", 0)) or 0)
    final_url = getattr(resp, "geturl", lambda: requested_url)() or requested_url
    headers = getattr(resp, "headers", None)
    content_type = headers.get("Content-Type", "") if headers else ""
    if status >= 400:
        reason = getattr(resp, "reason", "") or ""
        return (_metadata(status, final_url, content_type, "", "", fmt)
                + f"\n错误[webfetch/http] HTTP {status} {reason}".rstrip())
    if method == "HEAD" or status == 204:
        return _metadata(status, final_url, content_type,
                         _detect_charset(headers, b"") if headers else "utf-8",
                         "", fmt)
    raw = resp.read(max_bytes + 1)
    truncated = len(raw) > max_bytes
    if truncated:
        raw = raw[:max_bytes]
    raw, decomp_err, decomp_truncated = _decompress(
        raw, headers.get("Content-Encoding", "") if headers else "", max_bytes)
    if decomp_err:
        return _metadata(status, final_url, content_type, "", "", fmt) + "\n" + decomp_err
    truncated = truncated or decomp_truncated
    if not _is_textual(content_type, raw):
        return (_metadata(status, final_url, content_type, "", "", fmt)
                + f"\n错误[webfetch/content-type] 不支持的内容类型: "
                  f"{content_type or '未声明'}")
    charset = _detect_charset(headers, raw) if headers else "utf-8"
    text = raw.decode(charset, errors="replace")
    title = _extract_title(text) if _looks_html(content_type, text) else ""
    if fmt == "raw":
        body = text
    elif _looks_html(content_type, text):
        extractor = _HTMLExtractor(markdown=(fmt == "markdown"))
        try:
            extractor.feed(text)
            extractor.close()
            body = extractor.text()
        except Exception as exc:
            return (_metadata(status, final_url, content_type, charset, title, fmt)
                    + f"\n错误[webfetch/decode] HTML 解析失败: {exc}")
    else:
        body = text
    notes: list[str] = []
    if truncated:
        notes.append(f"（响应超过 max_bytes={max_bytes}——已截断）")
    if max_chars and len(body) > max_chars:
        body = body[:max_chars] + "\n... [truncated]"
        notes.append(f"（正文超过 max_chars={max_chars}）")
    meta = _metadata(status, final_url, content_type, charset, title, fmt)
    if not body and not notes:
        return meta
    return meta + "\n---\n" + body + ("\n" + " ".join(notes) if notes else "")


def _resolve_body_cap(max_body_bytes: int | None) -> int:
    """解析请求体上限：None/0 都落到 2MiB 硬上限；负数/超硬上限显式拒绝。"""
    if max_body_bytes is None:
        return _MAX_BODY_BYTES
    try:
        cap = int(max_body_bytes)
    except (TypeError, ValueError) as exc:
        raise ValueError("max_body_bytes 必须是整数") from exc
    if cap < 0:
        raise ValueError("max_body_bytes 不能为负")
    if cap > _MAX_BODY_BYTES:
        raise ValueError(
            f"max_body_bytes 不得超过 {_MAX_BODY_BYTES} 字节（硬上限）")
    return _MAX_BODY_BYTES if cap == 0 else cap


def _fetch(url: str, *, timeout: float | None, max_bytes: int,
           hard_max_bytes: int, max_chars: int,
           method: str = "GET", headers: dict[str, Any] | None = None,
           body: str | None = None, fmt: str = "text",
           max_redirects: int = MAX_WEBFETCH_REDIRECTS,
           max_body_bytes: int | None = None,
           retry: bool = False,
           policy: _SSRFPolicy | None = None) -> str:
    """抓取 URL 并返回元数据 + 文本/Markdown/raw（预算内）。"""
    method = (method or "GET").upper()
    if method not in _ALLOWED_METHODS:
        return f"错误[webfetch/http] 不支持的方法: {method}"
    if fmt not in _FORMATS:
        return f"错误[webfetch/content-type] 不支持的 format: {fmt}"
    if method in {"GET", "HEAD"} and body is not None:
        return f"错误[webfetch/http] {method} 不允许 body"
    body_bytes: bytes | None = None
    if body is not None:
        if not isinstance(body, str):
            return "错误[webfetch/http] body 必须是字符串"
        body_bytes = body.encode("utf-8")
        try:
            body_cap = _resolve_body_cap(max_body_bytes)
        except ValueError as exc:
            return f"错误[webfetch/http] {exc}"
        if len(body_bytes) > body_cap:
            return f"错误[webfetch/http] body 超过 {body_cap} 字节上限"
    _parsed, error = _validate_fetch_url(url, policy=policy)
    if error:
        return error
    req_headers, error = _prepare_headers(headers, body=body_bytes)
    if error:
        return error
    clamped = bool(max_bytes and max_bytes > hard_max_bytes)
    effective_bytes = (max_bytes if 0 < max_bytes < hard_max_bytes
                       else hard_max_bytes)
    if max_redirects < 0:
        return "错误[webfetch/redirect] max_redirects 不能为负"
    if max_redirects > _MAX_REDIRECTS_LIMIT:
        max_redirects = _MAX_REDIRECTS_LIMIT
    follow = method in {"GET", "HEAD"}
    attempts = 2 if (retry and method == "GET") else 1

    from deeparche.core.tools import get_active_cancellables
    reg = get_active_cancellables()
    holder: dict[str, Any] = {}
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

    if reg is not None:
        reg.add(_interrupt)
    try:
        for attempt in range(attempts):
            req = urllib.request.Request(
                url, data=body_bytes, headers=req_headers, method=method)
            opener = urllib.request.build_opener(_SafeRedirectHandler(
                max_redirects=max_redirects, follow_redirects=follow,
                policy=policy))
            try:
                resp = opener.open(req, timeout=timeout)
                holder["resp"] = resp
            except _RedirectBlocked as exc:
                return str(exc)
            except urllib.error.HTTPError as exc:
                resp = exc
                holder["resp"] = resp
            except (socket.timeout, TimeoutError) as exc:
                if cancelled:
                    return "错误[webfetch/cancelled] 请求已取消"
                return f"错误[webfetch/timeout] {exc}"
            except urllib.error.URLError as exc:
                if cancelled:
                    return "错误[webfetch/cancelled] 请求已取消"
                reason = getattr(exc, "reason", exc)
                if isinstance(reason, (socket.timeout, TimeoutError)):
                    return f"错误[webfetch/timeout] {reason}"
                return f"错误[webfetch/http] 请求失败: {reason}"
            except Exception as exc:
                if cancelled:
                    return "错误[webfetch/cancelled] 请求已取消"
                return f"错误[webfetch/http] 请求失败: {exc}"
            status = int(getattr(resp, "status", getattr(resp, "code", 0)) or 0)
            if (attempt + 1 < attempts and method == "GET"
                    and status in _RETRY_STATUS):
                try:
                    resp.close()
                except Exception:
                    pass
                holder.pop("resp", None)
                continue
            try:
                try:
                    result = _render_response(
                        resp, url, method=method, fmt=fmt,
                        max_bytes=effective_bytes, max_chars=max_chars)
                finally:
                    try:
                        resp.close()
                    except Exception:
                        pass
            except (socket.timeout, TimeoutError) as exc:
                if cancelled:
                    return "错误[webfetch/cancelled] 请求已取消"
                return f"错误[webfetch/timeout] {exc}"
            except Exception as exc:
                if cancelled:
                    return "错误[webfetch/cancelled] 请求已取消"
                return f"错误[webfetch/http] 读取响应失败: {exc}"
            if clamped and "max_bytes" not in result:
                result += (f"\n（响应超过安全上限 "
                           f"{hard_max_bytes // (1024 * 1024)}MB——已截断）")
            if cancelled:
                return "错误[webfetch/cancelled] 请求已取消"
            return result
    finally:
        if reg is not None:
            reg.discard(_interrupt)
    return "错误[webfetch/http] 未完成请求"


def register_webfetch_tool(registry: ToolRegistry, *,
                           work_dir: str | None = None,
                           dump_dir: str | None = None,
                           limits: ToolLimits | None = None) -> None:
    """注册 webfetch（只读）与 webfetch_mutate（副作用）两个工具。"""
    lim = limits or ToolLimits()

    redirect_default = max(0, min(_MAX_REDIRECTS_LIMIT,
                                  int(lim.webfetch_max_redirects)))
    body_default = min(_MAX_BODY_BYTES,
                       int(lim.webfetch_max_body_bytes))
    if body_default < 0:
        raise ValueError("webfetch.max_body_bytes 不能为负")
    policy = _compile_ssrf_policy(
        lim.webfetch_block_private_addresses,
        lim.webfetch_allowed_private_hosts)

    def _run(tool_name: str, allowed: tuple[str, ...], *,
             url: str, method: str, headers: dict[str, str] | None,
             body: str | None, output_format: str,
             timeout: float | None, max_bytes: int | None,
             max_chars: int | None,
             max_body_bytes: int | None = None) -> str:
        method = (method or allowed[0]).upper()
        if method not in allowed:
            return (f"错误[webfetch/http] {tool_name} 只接受 "
                    f"{'/'.join(allowed)}（收到 {method}）")
        if tool_name == "webfetch" and body is not None:
            return "错误[webfetch/http] webfetch 不接受 body（请使用 webfetch_mutate）"
        t = resolve_limit(timeout, lim.webfetch_timeout_s)
        b = int(resolve_limit(max_bytes, lim.webfetch_max_bytes))
        c = int(resolve_limit(max_chars, lim.webfetch_max_chars))
        if max_body_bytes is None:
            max_body_bytes = body_default
        text = _fetch(
            url, timeout=(None if t <= 0 else float(t)),
            max_bytes=b, hard_max_bytes=lim.webfetch_hard_max_bytes,
            max_chars=c, method=method, headers=headers, body=body,
            fmt=output_format, max_body_bytes=max_body_bytes, policy=policy)
        return store_preview(text, tool_name, dump_dir,
                             lim.result_budget, work_dir)

    def webfetch(url: str, method: str = "GET",
                 headers: dict[str, str] | None = None,
                 format: str = "text",
                 timeout: float | None = None,
                 max_bytes: int | None = None,
                 max_chars: int | None = None,
                 max_redirects: int = redirect_default,
                 retry: bool = False) -> str:
        """只读抓取 URL（GET/HEAD），返回元数据 + 内容。"""
        if max_redirects < 0:
            return "错误[webfetch/redirect] max_redirects 不能为负"
        # _run 不接收 body；webfetch 的 schema 也没有 body。
        t = resolve_limit(timeout, lim.webfetch_timeout_s)
        b = int(resolve_limit(max_bytes, lim.webfetch_max_bytes))
        c = int(resolve_limit(max_chars, lim.webfetch_max_chars))
        method = (method or "GET").upper()
        if method not in _READ_METHODS:
            return (f"错误[webfetch/http] webfetch 只接受 GET/HEAD"
                    f"（收到 {method}）")
        text = _fetch(
            url, timeout=(None if t <= 0 else float(t)),
            max_bytes=b, hard_max_bytes=lim.webfetch_hard_max_bytes,
            max_chars=c, method=method, headers=headers, body=None,
            fmt=format, max_redirects=max_redirects, retry=retry,
            policy=policy)
        return store_preview(text, "webfetch", dump_dir,
                             lim.result_budget, work_dir)

    def webfetch_mutate(url: str, method: str = "POST",
                        headers: dict[str, str] | None = None,
                        body: str | None = None,
                        format: str = "text",
                        timeout: float | None = None,
                        max_bytes: int | None = None,
                        max_chars: int | None = None,
                        max_body_bytes: int | None = None) -> str:
        """执行有副作用的 HTTP 方法（POST/PUT/PATCH/DELETE）。"""
        return _run(
            "webfetch_mutate", _MUTATE_METHODS, url=url, method=method,
            headers=headers, body=body, output_format=format,
            timeout=timeout, max_bytes=max_bytes, max_chars=max_chars,
            max_body_bytes=max_body_bytes)

    registry.add(
        name="webfetch",
        description=(
            "只读抓取 URL（http/https；仅 GET/HEAD）。支持 headers/API-key header；"
            "format=text|markdown|raw；返回状态码/最终 URL/content-type/charset/title。"
            "超预算自动落盘（返回预览+路径）。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "抓取地址（http/https）"},
                "method": {"type": "string",
                           "enum": list(_READ_METHODS),
                           "default": "GET"},
                "headers": {
                    "type": "object",
                    "additionalProperties": {"type": "string"},
                    "description": "请求头（Authorization/X-API-Key 等；不回显）",
                },
                "format": {"type": "string",
                           "enum": list(_FORMATS),
                           "default": "text"},
                "timeout": {"type": "number",
                            "description": f"超时秒数（默认 {int(lim.webfetch_timeout_s)}；0=不限）"},
                "max_bytes": {"type": "integer",
                              "description": (f"响应字节上限（默认 "
                                              f"{lim.webfetch_max_bytes // (1024 * 1024)}MiB"
                                              f"；0=不限）")},
                "max_chars": {"type": "integer",
                              "description": "文本字符上限（默认 0=不限）"},
                "max_redirects": {"type": "integer", "minimum": 0,
                                  "maximum": _MAX_REDIRECTS_LIMIT,
                                  "default": redirect_default},
                "retry": {"type": "boolean", "default": False,
                          "description": "仅 GET 429/5xx 单次重试"},
            },
            "required": ["url"],
        },
        fn=webfetch,
        read_only=True,
        network_access=True,
        risk_level="medium",
        path_args=(),
        resource_args={"url": "net"},
    )

    registry.add(
        name="webfetch_mutate",
        description=(
            "对 URL 执行有副作用的 HTTP 方法（POST/PUT/PATCH/DELETE）。"
            "高风险、需审批；支持 headers/body/API-key header；不跟随重定向、"
            "不自动重试；不托管 cookie/session/OAuth。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "目标地址（http/https）"},
                "method": {"type": "string",
                           "enum": list(_MUTATE_METHODS),
                           "default": "POST"},
                "headers": {
                    "type": "object",
                    "additionalProperties": {"type": "string"},
                    "description": "请求头（Authorization/X-API-Key 等；不回显）",
                },
                "body": {"type": "string",
                         "description": "请求体（UTF-8）"},
                "format": {"type": "string",
                           "enum": list(_FORMATS),
                           "default": "text"},
                "timeout": {"type": "number",
                            "description": f"超时秒数（默认 {int(lim.webfetch_timeout_s)}；0=不限）"},
                "max_bytes": {"type": "integer",
                              "description": (f"响应字节上限（默认 "
                                              f"{lim.webfetch_max_bytes // (1024 * 1024)}MiB"
                                              f"；0=不限）")},
                "max_chars": {"type": "integer",
                              "description": "文本字符上限（默认 0=不限）"},
                "max_body_bytes": {"type": "integer", "minimum": 0,
                                   "maximum": _MAX_BODY_BYTES,
                                   "default": body_default,
                                   "description": (
                                       "请求体字节上限（0=不限（硬上限 2MiB）；"
                                       f"默认 {body_default}；负数拒绝）")},
            },
            "required": ["url"],
        },
        fn=webfetch_mutate,
        network_access=True,
        risk_level="high",
        path_args=(),
        resource_args={"url": "net"},
    )
