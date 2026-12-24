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


def _with_local_webfetch(fn):
    import deeparche.builtin.webfetch_tool as wf

    peer = _serve()
    origin = _serve(peer.server_address[1])
    orig = wf._ssrf_check

    def _allow_loopback(parsed):
        # 传输测试只放行 loopback；私网/元数据重定向仍走真实 SSRF 逻辑。
        if parsed.hostname == "127.0.0.1":
            return None
        return orig(parsed)

    wf._ssrf_check = _allow_loopback
    try:
        fn(wf, f"http://127.0.0.1:{origin.server_address[1]}",
           f"http://127.0.0.1:{peer.server_address[1]}")
    finally:
        wf._ssrf_check = orig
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
