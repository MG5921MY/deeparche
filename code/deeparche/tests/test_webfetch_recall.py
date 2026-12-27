#!/usr/bin/env python3
"""
内置工具安全套件（2026-08-13 生产就绪）——webfetch SSRF + recall 路径约束。

覆盖：
- webfetch._ssrf_check：内网/回环/云元数据/IPv6 回环/多记录任一内网 →
  拒绝；公网 → 放行；解析失败 → 拒绝（fail-closed）
- recall dir 约束：越界（../、绝对路径指向记忆库外）→ 拒绝；
  合法子目录 → 正常检索（全库/子目录/两级目录）

运行：python tests/test_webfetch_recall.py
"""

import gzip
import json
import os
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

code_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, code_dir)
from deeparche.tests._test_bootstrap import setup_stdout  # 导入即钉扎临时根（.tmp/scratch/）


# ============================================================
# webfetch SSRF 防护（mock DNS 解析——不真发请求）
# ============================================================

def test_ssrf_internal_blocked():
    """内网/回环/云元数据/多记录任一内网 → 拒绝（mock 解析）。"""
    import socket as real_socket
    import deeparche.builtin.webfetch_tool as wf

    table = {
        "internal.example.com": [("10.1.2.3", 0)],
        "localhost": [("127.0.0.1", 0)],
        "169.254.169.254": [("169.254.169.254", 0)],
        "multi.example.com": [("93.184.216.34", 0), ("192.168.1.1", 0)],
        "public.example.com": [("93.184.216.34", 0)],
    }

    def fake_resolve(host, port=None):
        if host == "bad.example.com":
            raise real_socket.gaierror("name resolution failed")
        entries = table.get(host, [("93.184.216.34", 0)])
        return [(0, 0, 0, "", (ip, p)) for ip, p in entries]

    orig = wf.socket.getaddrinfo
    wf.socket.getaddrinfo = fake_resolve
    try:
        # 拒绝组（mock 解析后按 IP 判定）
        assert wf._ssrf_check(urlparse("http://internal.example.com/x")) is not None
        assert wf._ssrf_check(urlparse("http://localhost/x")) is not None
        assert wf._ssrf_check(urlparse("http://169.254.169.254/latest/meta-data")) is not None
        assert wf._ssrf_check(urlparse("http://multi.example.com/x")) is not None, \
            "多记录任一命中内网即拒"
        assert wf._ssrf_check(urlparse("http://bad.example.com/x")) is not None, \
            "解析失败 fail-closed"
        # 放行组
        assert wf._ssrf_check(urlparse("http://public.example.com/x")) is None
    finally:
        wf.socket.getaddrinfo = orig
    print("✅ webfetch SSRF（内网/回环/元数据/多记录/解析失败拒绝 + 公网放行）")


def test_ssrf_ipv6_and_literal_ips():
    """IPv6 回环与数字 IP 直连拒绝（真实解析——数字 IP 不联网）。"""
    import deeparche.builtin.webfetch_tool as wf

    assert wf._ssrf_check(urlparse("http://[::1]/x")) is not None
    assert wf._ssrf_check(urlparse("http://127.0.0.1/x")) is not None
    assert wf._ssrf_check(urlparse("http://10.0.0.5/x")) is not None
    assert wf._ssrf_check(urlparse("http://[::ffff:10.0.0.1]/x")) is not None, \
        "IPv4-mapped IPv6 必须按 IPv4 私网拒绝"
    # 非 http/https 拒绝（回归；_fetch 新签名带预算参数）
    r = wf._fetch("ftp://example.com/x", timeout=None, max_bytes=0,
                  hard_max_bytes=50 * 1024 * 1024, max_chars=0)
    assert "仅支持 http/https" in r
    print("✅ webfetch IPv6 回环/数字 IP（真实解析拒绝）")


def test_webfetch_redirect_guard():
    """0.43.1：逐跳 redirect 校验（私网/非 http/userinfo/跳数）。"""
    import urllib.request
    import deeparche.builtin.webfetch_tool as wf

    _parsed, err = wf._validate_fetch_url("http://user:pass@93.184.216.34/x")
    assert err and "userinfo" in err, err
    _parsed, err = wf._validate_fetch_url("file:///etc/passwd")
    assert err and "仅支持 http/https" in err, err
    for bad_url, needle in (
            ("", "URL 不能为空"),
            ("   ", "URL 不能为空"),
            ("example.com/x", "URL 缺少协议"),
            ("//example.com/x", "URL 缺少协议"),
            ("ftp://x", "不支持的协议 ftp")):
        _parsed, err = wf._validate_fetch_url(bad_url)
        assert err and needle in err, (bad_url, err)

    req = urllib.request.Request("http://93.184.216.34/start")
    ok = wf._SafeRedirectHandler().redirect_request(
        req, None, 302, "Found", {}, "http://93.184.216.34/next")
    assert ok is not None, "公网 http/https redirect 应放行"

    try:
        wf._SafeRedirectHandler().redirect_request(
            req, None, 302, "Found", {}, "http://169.254.169.254/latest")
    except wf._RedirectBlocked as exc:
        assert "目标被拒绝" in str(exc) and "SSRF" in str(exc), exc
    else:
        raise AssertionError("私网 redirect 必须拒绝")

    try:
        wf._SafeRedirectHandler().redirect_request(
            req, None, 302, "Found", {}, "file:///etc/passwd")
    except wf._RedirectBlocked as exc:
        assert "仅支持 http/https" in str(exc), exc
    else:
        raise AssertionError("非 http redirect 必须拒绝")

    h = wf._SafeRedirectHandler(max_redirects=2)
    for i in range(2):
        h.redirect_request(req, None, 302, "Found", {},
                           f"http://93.184.216.34/{i}")
    try:
        h.redirect_request(req, None, 302, "Found", {},
                           "http://93.184.216.34/overflow")
    except wf._RedirectBlocked as exc:
        assert "超过 2 跳" in str(exc), exc
    else:
        raise AssertionError("超过最大跳数必须拒绝")
    print("✅ webfetch redirect：私网/非 http/userinfo/跳数逐跳拒绝")


# ============================================================
# recall dir 路径约束
# ============================================================

# ============================================================
# webfetch HTTP 完整能力（本地 loopback server；不依赖外网）
# ============================================================

_HTML = (b"<html><head><title>T &amp; X</title></head><body>"
         b"<h1>Heading</h1><p>Hello <a href='/x'>link</a> &amp; bye</p>"
         b"<ul><li>one</li><li>two</li></ul><pre>code</pre>"
         b"<script>bad()</script></body></html>")


class _WFHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    peer_port = 0
    retry_count = 0

    def log_message(self, *args):
        pass

    def _send(self, code: int, body: bytes = b"", headers: dict | None = None):
        self.send_response(code)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD" and body:
            try:
                self.wfile.write(body)
            except OSError:
                pass

    def _echo(self):
        n = int(self.headers.get("Content-Length", "0") or "0")
        data = self.rfile.read(n) if n else b""
        body = json.dumps({
            "method": self.command,
            "body": data.decode("utf-8", "replace"),
            "authorization": self.headers.get("Authorization"),
            "x_test": self.headers.get("X-Test"),
        }).encode("utf-8")
        self._send(200, body, {"Content-Type": "application/json"})

    def do_GET(self):
        if self.path == "/html":
            self._send(200, _HTML, {"Content-Type": "text/html; charset=utf-8"})
        elif self.path == "/gzip":
            self._send(200, gzip.compress(_HTML),
                       {"Content-Type": "text/html", "Content-Encoding": "gzip"})
        elif self.path == "/br":
            self._send(200, gzip.compress(_HTML),
                       {"Content-Type": "text/html", "Content-Encoding": "br"})
        elif self.path == "/status/204":
            self._send(204, b"")
        elif self.path == "/gbk":
            self._send(200, "中文测试".encode("gbk"),
                       {"Content-Type": "text/plain; charset=gbk"})
        elif self.path == "/binary":
            self._send(200, b"\x00\x01\x02",
                       {"Content-Type": "application/octet-stream"})
        elif self.path == "/binary-no-ct":
            self._send(200, b"\x00\x01\x02")
        elif self.path == "/large":
            self._send(200, b"x" * 5000, {"Content-Type": "text/plain"})
        elif self.path == "/json":
            self._send(200, b'{"ok": true}', {"Content-Type": "application/json"})
        elif self.path == "/status/404":
            self._send(404, b"not found", {"Content-Type": "text/plain"})
        elif self.path == "/status/500":
            self._send(500, b"server error", {"Content-Type": "text/plain"})
        elif self.path == "/retry":
            type(self).retry_count += 1
            if type(self).retry_count == 1:
                self._send(500, b"retry", {"Content-Type": "text/plain"})
            else:
                self._send(200, b"recovered", {"Content-Type": "text/plain"})
        elif self.path == "/slow":
            time.sleep(0.5)
            self._send(200, b"slow", {"Content-Type": "text/plain"})
        elif self.path == "/redirect-html":
            self._send(302, b"", {"Location": "/html"})
        elif self.path == "/redirect-echo":
            self._send(302, b"", {"Location": "/echo"})
        elif self.path == "/redirect-private":
            self._send(302, b"", {"Location": "http://169.254.169.254/latest"})
        elif self.path == "/redirect-loop":
            self._send(302, b"", {"Location": "/redirect-loop"})
        elif self.path == "/redirect-cross":
            self._send(302, b"", {
                "Location": f"http://127.0.0.1:{self.peer_port}/echo"})
        elif self.path == "/echo":
            self._echo()
        else:
            self._send(200, b"ok", {"Content-Type": "text/plain"})

    def do_HEAD(self):
        self._send(200, b"body-should-not-read", {"Content-Type": "text/plain"})

    def do_POST(self):
        if self.path in ("/redirect-html", "/retry"):
            n = int(self.headers.get("Content-Length", "0") or "0")
            if n:
                self.rfile.read(n)
            if self.path == "/redirect-html":
                self._send(302, b"", {"Location": "/html"})
            else:
                type(self).retry_count += 1
                self._send(500, b"no-retry", {"Content-Type": "text/plain"})
        else:
            self._echo()

    def do_PUT(self):
        self._echo()

    def do_PATCH(self):
        self._echo()

    def do_DELETE(self):
        self._echo()


def _serve(peer_port: int = 0):
    _WFHandler.peer_port = peer_port
    _WFHandler.retry_count = 0
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _WFHandler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def _with_dns(table):
    """临时替换 socket.getaddrinfo（按 hostname 查表；值是异常则抛出）。"""
    import unittest.mock as mock
    import deeparche.builtin.webfetch_tool as wf

    def fake_resolve(host, port=None):
        if host not in table:
            raise AssertionError(f"未预期的 DNS 查询: {host}")
        value = table[host]
        if isinstance(value, BaseException):
            raise value
        return [(0, 0, 0, "", (ip, 0)) for ip in value]

    return mock.patch.object(wf.socket, "getaddrinfo", fake_resolve)


def _with_local_webfetch(fn):
    import deeparche.builtin.webfetch_tool as wf

    peer = _serve()
    origin = _serve(peer.server_address[1])
    policy = wf._compile_ssrf_policy(True, ("127.0.0.1",))
    orig_fetch = wf._fetch

    def _fetch_with_policy(*args, **kwargs):
        # 传输测试只注入固定信任 policy；非可信私网/元数据重定向仍走真实判定。
        kwargs.setdefault("policy", policy)
        return orig_fetch(*args, **kwargs)

    wf._fetch = _fetch_with_policy
    try:
        fn(wf, f"http://127.0.0.1:{origin.server_address[1]}",
           f"http://127.0.0.1:{peer.server_address[1]}")
    finally:
        wf._fetch = orig_fetch
        origin.shutdown()
        peer.shutdown()


def test_webfetch_http_methods_headers_body():
    """GET/HEAD/POST/PUT/PATCH/DELETE + headers/body。"""
    def run(wf, base, _peer):
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            out = wf._fetch(
                base + "/echo", timeout=2, max_bytes=100000,
                hard_max_bytes=1000000, max_chars=0, method=method,
                headers={"Authorization": "Bearer secret", "X-Test": "v"},
                body="hello")
            assert f'"method": "{method}"' in out, out
            assert '"body": "hello"' in out, out
            assert '"authorization": "Bearer secret"' in out, out
            assert '"x_test": "v"' in out, out
        get_out = wf._fetch(base + "/echo", timeout=2, max_bytes=100000,
                            hard_max_bytes=1000000, max_chars=0)
        assert '"method": "GET"' in get_out
        head_out = wf._fetch(base + "/echo", timeout=2, max_bytes=100000,
                             hard_max_bytes=1000000, max_chars=0, method="HEAD")
        assert "状态: 200" in head_out and "\n---\n" not in head_out
        assert "body-should-not-read" not in head_out
        assert wf._fetch(base + "/html", timeout=2, max_bytes=100000,
                         hard_max_bytes=1000000, max_chars=0,
                         method="GET", body="x").startswith("错误[webfetch/http]")
        assert "不支持的方法" in wf._fetch(
            base + "/html", timeout=2, max_bytes=100000,
            hard_max_bytes=1000000, max_chars=0, method="OPTIONS")
        assert "header" in wf._fetch(
            base + "/html", timeout=2, max_bytes=100000,
            hard_max_bytes=1000000, max_chars=0,
            headers={"Host": "evil"}).lower()
        bad_headers = wf._fetch(
            base + "/html", timeout=2, max_bytes=100000,
            hard_max_bytes=1000000, max_chars=0, headers=["not", "dict"])
        assert "必须是对象" in bad_headers, bad_headers
    _with_local_webfetch(run)
    print("✅ webfetch 方法/headers/body（HEAD 无 body；副作用方法不重试）")


def test_webfetch_redirect_cross_origin_and_limits():
    """redirect 逐跳 + 跨 origin 去敏感头 + 非 GET/HEAD 不跟随。"""
    def run(wf, base, peer):
        out = wf._fetch(base + "/redirect-html", timeout=2, max_bytes=100000,
                        hard_max_bytes=1000000, max_chars=0)
        assert "状态: 200" in out and "Heading" in out
        same = wf._fetch(
            base + "/redirect-echo", timeout=2, max_bytes=100000,
            hard_max_bytes=1000000, max_chars=0,
            headers={"Authorization": "Bearer secret", "X-Test": "v"})
        assert '"authorization": "Bearer secret"' in same, same
        assert '"x_test": "v"' in same, same
        cross = wf._fetch(
            base + "/redirect-cross", timeout=2, max_bytes=100000,
            hard_max_bytes=1000000, max_chars=0,
            headers={"Authorization": "Bearer secret", "X-Test": "v"})
        assert "状态: 200" in cross, cross
        assert '"authorization": null' in cross, cross
        assert '"x_test": null' in cross, cross
        private = wf._fetch(base + "/redirect-private", timeout=2,
                            max_bytes=100000, hard_max_bytes=1000000,
                            max_chars=0)
        assert "webfetch/redirect" in private and "SSRF" in private, private
        loop = wf._fetch(base + "/redirect-loop", timeout=2,
                         max_bytes=100000, hard_max_bytes=1000000,
                         max_chars=0, max_redirects=2)
        assert "超过 2 跳" in loop, loop
        post = wf._fetch(base + "/redirect-html", timeout=2,
                         max_bytes=100000, hard_max_bytes=1000000,
                         max_chars=0, method="POST", body="x")
        assert "非 GET/HEAD" in post, post
    _with_local_webfetch(run)
    print("✅ webfetch redirect：跨源去敏感头、私网/跳数/非 GET 拒绝")


def test_webfetch_content_formats_gzip_charset():
    """content-type/charset/gzip + text/markdown/raw。"""
    def run(wf, base, _peer):
        text = wf._fetch(base + "/html", timeout=2, max_bytes=100000,
                         hard_max_bytes=1000000, max_chars=0)
        assert "标题: T & X" in text and "Heading" in text
        assert "Hello link & bye" in text and "<h1>" not in text
        assert "bad()" not in text
        md = wf._fetch(base + "/html", timeout=2, max_bytes=100000,
                       hard_max_bytes=1000000, max_chars=0, fmt="markdown")
        assert "# Heading" in md and "[link](/x)" in md and "- one" in md
        assert "```" in md
        raw = wf._fetch(base + "/html", timeout=2, max_bytes=100000,
                        hard_max_bytes=1000000, max_chars=0, fmt="raw")
        assert "<h1>Heading</h1>" in raw
        gz = wf._fetch(base + "/gzip", timeout=2, max_bytes=100000,
                       hard_max_bytes=1000000, max_chars=0)
        assert "Heading" in gz and "标题: T & X" in gz
        br = wf._fetch(base + "/br", timeout=2, max_bytes=100000,
                       hard_max_bytes=1000000, max_chars=0)
        assert "webfetch/decode" in br and "br" in br
        gbk = wf._fetch(base + "/gbk", timeout=2, max_bytes=100000,
                        hard_max_bytes=1000000, max_chars=0)
        assert "中文测试" in gbk and "Charset: gbk" in gbk
        binary = wf._fetch(base + "/binary", timeout=2, max_bytes=100000,
                           hard_max_bytes=1000000, max_chars=0)
        assert "webfetch/content-type" in binary and "octet-stream" in binary
        no_ct = wf._fetch(base + "/binary-no-ct", timeout=2,
                          max_bytes=100000, hard_max_bytes=1000000, max_chars=0)
        assert "webfetch/content-type" in no_ct and "未声明" in no_ct, no_ct
        assert "(none)" not in no_ct, no_ct
    _with_local_webfetch(run)
    print("✅ webfetch content-type/charset/gzip + text/markdown/raw")


def test_webfetch_status_retry_timeout_budget():
    """状态/错误分类、GET 单次重试、超时、预算。"""
    def run(wf, base, _peer):
        r204 = wf._fetch(base + "/status/204", timeout=2, max_bytes=100000,
                         hard_max_bytes=1000000, max_chars=0)
        assert "状态: 204" in r204 and "\n---\n" not in r204, r204
        r404 = wf._fetch(base + "/status/404", timeout=2, max_bytes=100000,
                         hard_max_bytes=1000000, max_chars=0,
                         headers={"Authorization": "Bearer secret"})
        assert "状态: 404" in r404 and "webfetch/http" in r404
        assert "Bearer secret" not in r404, "错误结果不得回显 Authorization"
        r500 = wf._fetch(base + "/status/500", timeout=2, max_bytes=100000,
                         hard_max_bytes=1000000, max_chars=0)
        assert "webfetch/http" in r500
        _WFHandler.retry_count = 0
        retried = wf._fetch(base + "/retry", timeout=2, max_bytes=100000,
                            hard_max_bytes=1000000, max_chars=0, retry=True)
        assert "recovered" in retried and _WFHandler.retry_count == 2
        _WFHandler.retry_count = 0
        no_retry = wf._fetch(base + "/retry", timeout=2, max_bytes=100000,
                             hard_max_bytes=1000000, max_chars=0,
                             method="POST", body="x", retry=True)
        assert "webfetch/http" in no_retry and _WFHandler.retry_count == 1
        timeout = wf._fetch(base + "/slow", timeout=0.05, max_bytes=100000,
                            hard_max_bytes=1000000, max_chars=0)
        assert "webfetch/timeout" in timeout, timeout
        budget = wf._fetch(base + "/large", timeout=2, max_bytes=100,
                           hard_max_bytes=1000000, max_chars=10)
        assert "max_bytes=100" in budget and "max_chars=10" in budget, budget
    _with_local_webfetch(run)
    print("✅ webfetch 状态/重试/超时/预算错误分类")


def test_ssrf_policy_default_from_limits_single_source():
    """默认策略由 ToolLimits 单源派生：guard on + 空名单仍拒私网/回环/元数据。"""
    from deeparche.builtin.limits import ToolLimits
    from deeparche.core.tools import ToolRegistry
    import deeparche.builtin.webfetch_tool as wf

    lim = ToolLimits()
    assert lim.webfetch_block_private_addresses is True
    assert lim.webfetch_allowed_private_hosts == ()
    policy = wf._compile_ssrf_policy(
        lim.webfetch_block_private_addresses,
        lim.webfetch_allowed_private_hosts)
    assert wf._DEFAULT_SSRF_POLICY == policy
    assert policy.enabled is True
    assert policy.trusted_host_exact == frozenset()
    assert policy.trusted_host_suffixes == ()
    assert policy.trusted_networks == ()
    for url in (
            "http://127.0.0.1/x",
            "http://10.0.0.5/x",
            "http://169.254.169.254/latest/meta-data",
            "http://[::1]/x",
            "http://[::ffff:10.0.0.1]/x"):
        err = wf._ssrf_check(urlparse(url))
        assert err and "错误[webfetch/ssrf]" in err, (url, err)
        err2 = wf._ssrf_check(urlparse(url), policy=policy)
        assert err2 and "SSRF" in err2, (url, err2)
    reg = ToolRegistry()
    wf.register_webfetch_tool(reg)
    out = reg.get("webfetch").fn(url="http://127.0.0.1/x")
    assert "错误[webfetch/ssrf]" in out and "SSRF" in out, out
    print("✅ SSRF 默认策略：ToolLimits 单源（guard on + 空名单仍拒私网/回环/元数据）")


def test_ssrf_policy_disabled_switch():
    """block_private_addresses=false：完全关闭 DNS/IP 预检（无隐藏 floor），
    scheme/userinfo/redirect 语义保持；loopback 可抓。"""
    import unittest.mock as mock
    import urllib.request
    from deeparche.builtin.limits import ToolLimits
    from deeparche.core.tools import ToolRegistry
    import deeparche.builtin.webfetch_tool as wf

    policy = wf._compile_ssrf_policy(False, ("not-used",))
    assert policy.enabled is False
    assert (policy.trusted_host_exact, policy.trusted_host_suffixes,
            policy.trusted_networks) == (frozenset(), (), ())
    with mock.patch.object(wf.socket, "getaddrinfo",
                           side_effect=AssertionError("不得调用 DNS 预检")):
        for url in (
                "http://127.0.0.1/x",
                "http://localhost/x",
                "http://169.254.169.254/latest/meta-data",
                "http://[::ffff:10.0.0.1]/x",
                "http://10.0.0.1/x"):
            assert wf._ssrf_check(urlparse(url), policy=policy) is None, url
        _p, err = wf._validate_fetch_url("ftp://127.0.0.1/x", policy=policy)
        assert err and "仅支持 http/https" in err, err
        _p, err = wf._validate_fetch_url("http://u:p@127.0.0.1/x",
                                         policy=policy)
        assert err and "userinfo" in err, err
    req = urllib.request.Request("http://127.0.0.1/start")
    for target, needle in (
            ("file:///etc/passwd", "仅支持 http/https"),
            ("http://user:pass@127.0.0.1/x", "userinfo")):
        try:
            wf._SafeRedirectHandler(policy=policy).redirect_request(
                req, None, 302, "Found", {}, target)
        except wf._RedirectBlocked as exc:
            assert needle in str(exc), exc
        else:
            raise AssertionError(f"重定向约束必须保持: {target}")
    try:
        wf._SafeRedirectHandler(follow_redirects=False,
                                policy=policy).redirect_request(
            req, None, 302, "Found", {}, "http://127.0.0.1/next")
    except wf._RedirectBlocked as exc:
        assert "非 GET/HEAD" in str(exc), exc
    else:
        raise AssertionError("非 GET/HEAD 不跟随必须保持")
    srv = _serve()
    try:
        port = srv.server_address[1]
        reg = ToolRegistry()
        wf.register_webfetch_tool(
            reg, limits=ToolLimits(webfetch_block_private_addresses=False))
        fetch = reg.get("webfetch").fn
        out = fetch(url=f"http://127.0.0.1:{port}/html")
        assert "状态: 200" in out and "Heading" in out, out
        local = fetch(url=f"http://localhost:{port}/html")
        assert "状态: 200" in local and "Heading" in local, local
    finally:
        srv.shutdown()
    print("✅ SSRF 开关关闭：无 DNS 预检/无隐藏 floor；scheme/userinfo/redirect 保持；"
          "loopback 可抓")


def test_ssrf_policy_allowlist_hosts_and_normalization():
    """名单：主机名精确 / *.suffix（仅子域）/ 字面 IP；大小写/尾点/IDNA 归一。"""
    import deeparche.builtin.webfetch_tool as wf

    exact = wf._compile_ssrf_policy(True, ("Wiki.Corp.Example.",))
    with _with_dns({
            "wiki.corp.example": ["10.0.0.7"],
            "wiki.corp.example.": ["10.0.0.7"],
            "other.corp.example": ["10.0.0.8"]}):
        assert wf._ssrf_check(urlparse("http://wiki.corp.example/x"),
                              policy=exact) is None
        assert wf._ssrf_check(urlparse("http://WIKI.CORP.EXAMPLE./x"),
                              policy=exact) is None
        err = wf._ssrf_check(urlparse("http://other.corp.example/x"),
                             policy=exact)
        assert err and "SSRF" in err, err

    wildcard = wf._compile_ssrf_policy(True, ("*.Corp.Example",))
    with _with_dns({
            "a.corp.example": ["10.1.1.1"],
            "a.b.corp.example.": ["10.1.1.2"],
            "corp.example": ["10.1.1.3"],
            "xcorp.example": ["10.1.1.4"]}):
        assert wf._ssrf_check(urlparse("http://a.corp.example/x"),
                              policy=wildcard) is None
        assert wf._ssrf_check(urlparse("http://a.b.corp.example./x"),
                              policy=wildcard) is None
        assert wf._ssrf_check(urlparse("http://corp.example/x"),
                              policy=wildcard) is not None, "apex 不放行"
        assert wf._ssrf_check(urlparse("http://xcorp.example/x"),
                              policy=wildcard) is not None, "xcorp 不得误匹配"

    idn = wf._compile_ssrf_policy(True, ("例え.jp", "*.例え.jp"))
    with _with_dns({
            "例え.jp": ["10.2.0.1"],
            "sub.例え.jp": ["10.2.0.2"],
            "xn--r8jz45g.jp": ["10.2.0.1"]}):
        assert wf._ssrf_check(urlparse("http://例え.jp/x"), policy=idn) is None
        assert wf._ssrf_check(urlparse("http://sub.例え.jp/x"),
                              policy=idn) is None
        assert wf._ssrf_check(urlparse("http://xn--r8jz45g.jp/x"),
                              policy=idn) is None

    literal = wf._compile_ssrf_policy(True, ("10.0.0.5", "::1"))
    with _with_dns({
            "10.0.0.5": ["10.0.0.5"],
            "::1": ["::1"],
            "10.0.0.6": ["10.0.0.6"]}):
        assert wf._ssrf_check(urlparse("http://10.0.0.5/x"),
                              policy=literal) is None
        assert wf._ssrf_check(urlparse("http://[::1]/x"),
                              policy=literal) is None
        err = wf._ssrf_check(urlparse("http://10.0.0.6/x"), policy=literal)
        assert err and "SSRF" in err, err
    with _with_dns({"internal.example": ["10.9.9.9"]}):
        err = wf._ssrf_check(urlparse("http://internal.example/x"),
                             policy=wildcard)
        assert err and "SSRF" in err, err
    print("✅ SSRF 名单（主机）：精确/*.suffix 仅子域/字面 IP + 大小写/尾点/IDNA 归一")


def test_ssrf_policy_allowlist_networks_and_multi_records():
    """IPv4/IPv6 CIDR、IPv4-mapped→IPv4 CIDR；多记录 any-blocked 与豁免。"""
    import deeparche.builtin.webfetch_tool as wf

    v4 = wf._compile_ssrf_policy(True, ("192.168.1.0/24", "10.0.0.0/8"))
    with _with_dns({
            "in.example": ["192.168.1.42"],
            "out.example": ["192.168.2.1"],
            "mapped.example": ["::ffff:10.1.2.3"],
            "mixed-deny.example": ["93.184.216.34", "172.16.0.9"],
            "mixed-ok.example": ["93.184.216.34", "192.168.1.9"]}):
        assert wf._ssrf_check(urlparse("http://in.example/x"),
                              policy=v4) is None
        err = wf._ssrf_check(urlparse("http://out.example/x"), policy=v4)
        assert err and "SSRF" in err, err
        assert wf._ssrf_check(urlparse("http://mapped.example/x"),
                              policy=v4) is None
        err = wf._ssrf_check(urlparse("http://mixed-deny.example/x"),
                             policy=v4)
        assert err and "SSRF" in err, err
        assert wf._ssrf_check(urlparse("http://mixed-ok.example/x"),
                              policy=v4) is None
    with _with_dns({"::ffff:10.0.0.5": ["::ffff:10.0.0.5"]}):
        assert wf._ssrf_check(urlparse("http://[::ffff:10.0.0.5]/x"),
                              policy=v4) is None
    v6 = wf._compile_ssrf_policy(True, ("fc00::/7",))
    with _with_dns({
            "v6in.example": ["fd12::1"],
            "v6out.example": ["2606:2800:220:1:248:1893:25c8:1946"],
            "v6link.example": ["fe80::1"]}):
        assert wf._ssrf_check(urlparse("http://v6in.example/x"),
                              policy=v6) is None
        assert wf._ssrf_check(urlparse("http://v6out.example/x"),
                              policy=v6) is None
        err = wf._ssrf_check(urlparse("http://v6link.example/x"), policy=v6)
        assert err and "SSRF" in err, err
    hostpol = wf._compile_ssrf_policy(True, ("mixed.example",))
    with _with_dns({"mixed.example": ["93.184.216.34", "10.1.2.3"]}):
        assert wf._ssrf_check(urlparse("http://mixed.example/x"),
                              policy=hostpol) is None
    with _with_dns({"secret.example": ["10.5.5.5"]}):
        err = wf._ssrf_check(urlparse("http://secret.example/x"))
        assert err and "SSRF" in err, err
    print("✅ SSRF 名单（网段）：IPv4/IPv6 CIDR + IPv4-mapped 命中 + 多记录 "
          "any-blocked/豁免")


def test_webfetch_policy_redirect_and_mutate_share_policy():
    """redirect 逐跳同 policy；webfetch_mutate 经 _run 共用同一 [tools.webfetch] policy。"""
    import urllib.request
    from deeparche.builtin.limits import ToolLimits
    from deeparche.core.tools import ToolRegistry
    import deeparche.builtin.webfetch_tool as wf

    trusted = wf._compile_ssrf_policy(True, ("127.0.0.1",))
    req = urllib.request.Request("http://127.0.0.1/start")
    ok = wf._SafeRedirectHandler(policy=trusted).redirect_request(
        req, None, 302, "Found", {}, "http://127.0.0.1:8080/next")
    assert ok is not None
    with _with_dns({"127.0.0.1": ["127.0.0.1"], "10.9.9.9": ["10.9.9.9"]}):
        try:
            wf._SafeRedirectHandler(policy=trusted).redirect_request(
                req, None, 302, "Found", {}, "http://10.9.9.9/secret")
        except wf._RedirectBlocked as exc:
            assert "目标被拒绝" in str(exc) and "SSRF" in str(exc), exc
        else:
            raise AssertionError("非可信私网 redirect 必须被同 policy 拒绝")
        try:
            wf._SafeRedirectHandler().redirect_request(
                req, None, 302, "Found", {}, "http://127.0.0.1:8080/next")
        except wf._RedirectBlocked as exc:
            assert "目标被拒绝" in str(exc), exc
        else:
            raise AssertionError("空名单 redirect 到私网必须拒绝")

    srv = _serve()
    try:
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        lim = ToolLimits(webfetch_block_private_addresses=True,
                         webfetch_allowed_private_hosts=("127.0.0.1",))
        reg = ToolRegistry()
        wf.register_webfetch_tool(reg, limits=lim)
        read = reg.get("webfetch").fn
        mutate = reg.get("webfetch_mutate").fn
        out = read(url=base + "/redirect-html")
        assert "状态: 200" in out and "Heading" in out, out
        out_m = mutate(url=base + "/echo", method="POST", body="hi")
        assert "状态: 200" in out_m and '"method": "POST"' in out_m, out_m
        out_bad = read(url=base + "/redirect-private")
        assert "webfetch/redirect" in out_bad and "SSRF" in out_bad, out_bad
        out_mut_bad = mutate(url="http://169.254.169.254/latest", method="POST")
        assert ("错误[webfetch/ssrf]" in out_mut_bad
                and "SSRF" in out_mut_bad), out_mut_bad
        out_nofollow = mutate(url=base + "/redirect-html", method="POST",
                              body="x")
        assert "非 GET/HEAD" in out_nofollow, out_nofollow
        _WFHandler.retry_count = 0
        out_retry = read(url=base + "/retry", retry=True)
        assert "recovered" in out_retry and _WFHandler.retry_count == 2, out_retry
        reg2 = ToolRegistry()
        wf.register_webfetch_tool(reg2)
        out_default = reg2.get("webfetch_mutate").fn(
            url=base + "/echo", method="POST", body="hi")
        assert ("错误[webfetch/ssrf]" in out_default
                and "SSRF" in out_default), out_default
    finally:
        srv.shutdown()
    print("✅ SSRF 接线：redirect 逐跳同 policy；webfetch_mutate 共用 policy 且不跟随重定向")


def test_ssrf_policy_invalid_entries_warn_and_drop():
    """非法名单条目（含 [::1]）→ RuntimeWarning 告警 + 丢弃；仍拦截（fail-closed）。"""
    import warnings
    import ipaddress
    from deeparche.builtin.limits import ToolLimits
    from deeparche.core.tools import ToolRegistry
    import deeparche.builtin.webfetch_tool as wf

    invalid = ["", "   ", "*", "*.", "http://evil.example",
               "evil.example/path", "host.example:8080", "user@host.example",
               "[::1]", "10.0.0.0/33", "fe80::1%eth0", "host.example?x",
               "host.example#f", "bad..host.example"]
    with warnings.catch_warnings(record=True) as got:
        warnings.simplefilter("always")
        policy = wf._compile_ssrf_policy(True, tuple(invalid))
    msgs = [str(w.message) for w in got]
    assert len(msgs) == len(invalid), (len(msgs), len(invalid), msgs)
    assert all("非法" in m for m in msgs), msgs
    assert all("[tools.webfetch]" not in m for m in msgs), \
        "builtin 告警不得带 [tools.webfetch] TOML 路径"
    assert policy.trusted_host_exact == frozenset()
    assert policy.trusted_host_suffixes == ()
    assert policy.trusted_networks == ()
    assert wf._ssrf_check(urlparse("http://[::1]/x"), policy=policy) is not None
    assert wf._ssrf_check(urlparse("http://127.0.0.1/x"), policy=policy) is not None

    with warnings.catch_warnings(record=True) as got:
        warnings.simplefilter("always")
        mixed = wf._compile_ssrf_policy(
            True, ("good.example", "*.corp.example", "10.0.0.0/8", "::1",
                   "", "*", "[::1]", "host:80", "10.0.0.0/99"))
    assert len(got) == 5, [str(w.message) for w in got]
    assert "good.example" in mixed.trusted_host_exact
    assert mixed.trusted_host_suffixes == (".corp.example",)
    assert ipaddress.IPv4Network("10.0.0.0/8") in mixed.trusted_networks
    assert ipaddress.IPv6Network("::1/128") in mixed.trusted_networks

    with warnings.catch_warnings(record=True) as got:
        warnings.simplefilter("always")
        reg = ToolRegistry()
        wf.register_webfetch_tool(
            reg, limits=ToolLimits(
                webfetch_allowed_private_hosts=("[::1]", "127.0.0.1")))
    assert len(got) == 1 and "非法" in str(got[0].message)
    assert "[tools.webfetch]" not in str(got[0].message)
    out_bad = reg.get("webfetch").fn(url="http://[::1]/x")
    assert "错误[webfetch/ssrf]" in out_bad and "SSRF" in out_bad, out_bad
    print("✅ SSRF 非法名单条目：RuntimeWarning（无 TOML 路径）+ 丢弃 + fail-closed")


def test_ssrf_policy_dns_failure_fail_closed():
    """guard=true 下 DNS 失败/无记录仍 fail-closed；enabled=False 不做预检。"""
    import socket as real_socket
    import deeparche.builtin.webfetch_tool as wf

    with _with_dns({
            "bad.example": real_socket.gaierror("name resolution failed"),
            "empty.example": []}):
        err = wf._ssrf_check(urlparse("http://bad.example/x"))
        assert err and "主机名解析失败" in err and "拒绝请求" in err, err
        assert "错误[webfetch/ssrf]" in err
        err = wf._ssrf_check(urlparse("http://empty.example/x"))
        assert err and "主机名解析失败" in err, err
    with _with_dns({"weird.example": ["not-an-ip"]}):
        err = wf._ssrf_check(urlparse("http://weird.example/x"))
        assert err and "地址记录无效" in err and "解析解析" not in err, err
    disabled = wf._compile_ssrf_policy(False, ())
    with _with_dns({
            "bad.example": real_socket.gaierror("name resolution failed")}):
        assert wf._ssrf_check(urlparse("http://bad.example/x"),
                              policy=disabled) is None
    print("✅ SSRF DNS 失败/无记录 fail-closed（guard=true）；disabled 不预检")


def test_webfetch_cancellation():
    """/slow + 主动取消 → webfetch/cancelled。"""
    import deeparche.core.tools as core_tools

    def run(wf, base, _peer):
        class _Reg:
            def __init__(self):
                self.fn = None

            def add(self, fn):
                self.fn = fn

            def discard(self, fn):
                self.fn = None

        reg = _Reg()
        orig = core_tools.get_active_cancellables
        core_tools.get_active_cancellables = lambda: reg
        timer = None
        try:
            timer = threading.Timer(0.1, lambda: reg.fn and reg.fn())
            timer.start()
            out = wf._fetch(base + "/slow", timeout=2, max_bytes=100000,
                            hard_max_bytes=1000000, max_chars=0)
        finally:
            if timer:
                timer.cancel()
            core_tools.get_active_cancellables = orig
        assert "webfetch/cancelled" in out, out
    _with_local_webfetch(run)
    print("✅ webfetch 取消 → webfetch/cancelled")


def _build_memory(tmp: str) -> tuple[str, object]:
    """构造记忆目录（project/ + timeline/YYYY-MM-DD/）+ 注册 recall 工具。"""
    from deeparche.core.tools import ToolRegistry
    import deeparche.builtin.recall_tool as rt

    mem = os.path.join(tmp, "memory")
    os.makedirs(os.path.join(mem, "project"))
    os.makedirs(os.path.join(mem, "timeline", "2026-08-13"))
    Path(mem, "project", "note.md").write_text("教训：路径要校验", encoding="utf-8")
    Path(mem, "timeline", "2026-08-13", "log.md").write_text("2026-08-13 记录 教训", encoding="utf-8")
    Path(tmp, "outside.md").write_text("工作区外秘密 教训", encoding="utf-8")

    reg = ToolRegistry()
    rt.register_recall_tool(reg, mem)
    return reg.get("recall").fn


def test_recall_normal_and_subdir():
    """正常检索：全库命中 + 子目录过滤 + 总数页脚（max_hits）。"""
    tmp = tempfile.mkdtemp(prefix="test_recall_")
    fn = _build_memory(tmp)
    out_all = fn(query="教训")
    assert "note.md" in out_all and "log.md" in out_all, out_all
    assert "outside.md" not in out_all, "记忆库外文件不应被检索"
    out_sub = fn(query="教训", dir="project")
    assert "note.md" in out_sub and "log.md" not in out_sub, out_sub
    # 命中数上限可见页脚（分页：total/本页/剩余/继续 offset）
    out_cap = fn(query="教训", max_hits=1)
    assert "共 2 命中——本页 1 条（offset=0）；剩余 1" in out_cap, out_cap
    assert "继续：offset=1" in out_cap, out_cap
    out_next = fn(query="教训", max_hits=1, offset=1)
    assert "本页 1 条（offset=1）" in out_next, out_next
    assert "已到末尾" in out_next, out_next
    print("✅ recall 正常检索（全库 + 子目录过滤 + 总数页脚）")


def test_recall_dir_traversal_blocked():
    """dir 越界拒绝：../ 与绝对路径指向记忆库外。"""
    tmp = tempfile.mkdtemp(prefix="test_recall_")
    fn = _build_memory(tmp)
    out1 = fn(query="教训", dir="../..")
    assert "超出记忆目录" in out1, out1
    out2 = fn(query="教训", dir=os.path.join(tmp, ".."))
    assert "超出记忆目录" in out2, out2
    print("✅ recall 越界 dir 拒绝（../ + 绝对路径）")


def _recall_fn(mem, *, limits=None):
    from deeparche.core.tools import ToolRegistry
    import deeparche.builtin.recall_tool as rt

    reg = ToolRegistry()
    rt.register_recall_tool(reg, mem, limits=limits)
    return reg.get("recall")


def test_recall_prunes_hidden_and_git_dirs():
    """`.git`/隐藏目录不进入遍历（其内部文件不得成为命中）。"""
    tmp = tempfile.mkdtemp(prefix="test_recall_")
    mem = Path(tmp) / "memory"
    (mem / "project").mkdir(parents=True)
    (mem / ".git").mkdir()
    (mem / ".git" / "config").write_text("needle in git", encoding="utf-8")
    (mem / ".hidden").mkdir()
    (mem / ".hidden" / "secret.md").write_text(
        "needle in hidden", encoding="utf-8")
    (mem / "project" / "ok.md").write_text("needle ok", encoding="utf-8")
    out = _recall_fn(mem).fn(query="needle")
    assert "ok.md" in out, out
    assert ".git" not in out and "config" not in out, out
    assert ".hidden" not in out and "secret.md" not in out, out
    print("✅ recall 剪枝 .git/隐藏目录")


def test_recall_multi_term_uses_earliest_match():
    """多词片段取所有命中词的最早位置（首词不存在时片段仍对准命中）。"""
    import dataclasses
    from deeparche.builtin.limits import ToolLimits

    tmp = tempfile.mkdtemp(prefix="test_recall_")
    mem = Path(tmp) / "memory"
    (mem / "project").mkdir(parents=True)
    content = ("A" * 3000) + "\nsecond_needle here\n" + ("B" * 3000)
    (mem / "project" / "long.md").write_text(content, encoding="utf-8")
    limits = dataclasses.replace(ToolLimits(), recall_snippet_chars=120)
    out = _recall_fn(mem, limits=limits).fn(
        query="absent_term second_needle")
    assert "second_needle" in out, out
    assert "long.md:2]" in out, out
    print("✅ recall 多词片段取最早命中词（path:line 对准）")


def test_recall_output_budget_keeps_footer():
    """工具级输出预算：命中被裁但总数页脚/续查 offset 完整可见。"""
    import dataclasses
    from deeparche.builtin.limits import ToolLimits

    tmp = tempfile.mkdtemp(prefix="test_recall_")
    mem = Path(tmp) / "memory"
    (mem / "timeline" / "2026-12-23").mkdir(parents=True)
    for i in range(60):
        (mem / "timeline" / "2026-12-23" / f"f{i:02d}.md").write_text(
            "needle " + ("x" * 300), encoding="utf-8")
    limits = dataclasses.replace(
        ToolLimits(), result_budget=1200, recall_footer_reserve=256,
        recall_snippet_chars=100)
    out = _recall_fn(mem, limits=limits).fn(query="needle")
    assert len(out) <= 1200, len(out)
    assert "共 60 命中" in out, out[:400]
    assert "继续：offset=" in out, out[-400:]
    print("✅ recall 输出预算 + 页脚保底（<=1200 字符，续查可见）")


def test_recall_skips_large_binary_and_symlink_outside():
    """单文件上限 / NUL 二进制 / symlink 越界：跳过且不报错。"""
    import dataclasses
    from deeparche.builtin.limits import ToolLimits

    tmp = tempfile.mkdtemp(prefix="test_recall_")
    mem = Path(tmp) / "memory"
    (mem / "project").mkdir(parents=True)
    outside = Path(tmp) / "outside.md"
    outside.write_text("needle outside", encoding="utf-8")
    (mem / "project" / "ok.md").write_text("needle ok", encoding="utf-8")
    (mem / "project" / "big.md").write_text(
        "needle " + ("x" * 500), encoding="utf-8")
    (mem / "project" / "bin.md").write_bytes(b"needle\x00binary")
    link = mem / "project" / "link.md"
    symlink_ok = True
    try:
        os.symlink(outside, link)
    except OSError:
        symlink_ok = False
    limits = dataclasses.replace(ToolLimits(), recall_file_max_bytes=200)
    out = _recall_fn(mem, limits=limits).fn(query="needle")
    assert "ok.md" in out, out
    assert "big.md" not in out, out
    assert "bin.md" not in out, out
    if symlink_ok:
        assert "link.md" not in out, "symlink 越界必须跳过"
        print("✅ recall 跳过超大/NUL 二进制/symlink 越界")
    else:
        assert not link.exists() or link.is_symlink()
        print("✅ recall 跳过超大/NUL 二进制（symlink 用例：当前账户无创建权限，"
              "按 OS 权限跳过 symlink 断言）")


def test_recall_orders_by_matched_terms_and_reports_line():
    """命中排序：命中词数降序；输出 `[相对路径:行号]`。"""
    tmp = tempfile.mkdtemp(prefix="test_recall_")
    mem = Path(tmp) / "memory"
    (mem / "project").mkdir(parents=True)
    (mem / "project" / "a.md").write_text("alpha only\n", encoding="utf-8")
    (mem / "project" / "b.md").write_text(
        "line1\nalpha beta\n", encoding="utf-8")
    out = _recall_fn(mem).fn(query="alpha beta")
    assert out.index("b.md:2]") < out.index("a.md:1]"), out
    print("✅ recall 命中按词数排序 + path:line")


def test_recall_schema_static_and_dir_injected():
    """模型可见 schema/description 固定；记忆目录由调用方注入（不发现）。"""
    import dataclasses
    from deeparche.builtin.limits import ToolLimits

    root1 = Path(tempfile.mkdtemp(prefix="test_recall_")) / "m1"
    root2 = Path(tempfile.mkdtemp(prefix="test_recall_")) / "m2"
    for root, marker in ((root1, "first"), (root2, "second")):
        (root / "project").mkdir(parents=True)
        (root / "project" / "note.md").write_text(
            f"{marker} needle", encoding="utf-8")
    d1 = _recall_fn(root1, limits=ToolLimits())
    d2 = _recall_fn(root2, limits=dataclasses.replace(
        ToolLimits(), recall_max_hits=1, recall_snippet_chars=40))
    d3 = _recall_fn(root2, limits=dataclasses.replace(
        ToolLimits(), recall_file_max_bytes=1, result_budget=100))
    assert d1.description == d2.description == d3.description, "工具描述必须固定"
    assert d1.parameters == d2.parameters == d3.parameters, "工具 schema 必须固定"
    for field in (d1.description, str(d1.parameters)):
        assert "m1" not in field and "m2" not in field, field
    out1 = d1.fn(query="needle")
    out2 = d2.fn(query="needle")
    assert "first" in out1 and "second" not in out1, out1
    assert "second" in out2 and "first" not in out2, out2
    print("✅ recall schema/description 固定 + memory_dir 调用方注入")


def test_recall_no_auto_injection():
    """注册 recall 只增加工具定义（不产生消息/上下文注入）。"""
    mem = Path(tempfile.mkdtemp(prefix="test_recall_")) / "memory"
    (mem / "project").mkdir(parents=True)
    (mem / "project" / "note.md").write_text("needle", encoding="utf-8")
    tool = _recall_fn(mem)
    assert tool.read_only is True
    assert "needle" not in tool.description
    print("✅ recall 不自动注入（描述不含记忆正文）")


if __name__ == "__main__":
    tests = [
        test_ssrf_internal_blocked,
        test_ssrf_ipv6_and_literal_ips,
        test_webfetch_redirect_guard,
        test_webfetch_http_methods_headers_body,
        test_webfetch_redirect_cross_origin_and_limits,
        test_webfetch_content_formats_gzip_charset,
        test_webfetch_status_retry_timeout_budget,
        test_ssrf_policy_default_from_limits_single_source,
        test_ssrf_policy_disabled_switch,
        test_ssrf_policy_allowlist_hosts_and_normalization,
        test_ssrf_policy_allowlist_networks_and_multi_records,
        test_webfetch_policy_redirect_and_mutate_share_policy,
        test_ssrf_policy_invalid_entries_warn_and_drop,
        test_ssrf_policy_dns_failure_fail_closed,
        test_webfetch_cancellation,
        test_recall_normal_and_subdir,
        test_recall_dir_traversal_blocked,
        test_recall_prunes_hidden_and_git_dirs,
        test_recall_multi_term_uses_earliest_match,
        test_recall_output_budget_keeps_footer,
        test_recall_skips_large_binary_and_symlink_outside,
        test_recall_orders_by_matched_terms_and_reports_line,
        test_recall_schema_static_and_dir_injected,
        test_recall_no_auto_injection,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    if failed:
        print(f"\n内置工具安全测试: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\n内置工具安全测试全部通过 ✅（{len(tests)} 项）")
