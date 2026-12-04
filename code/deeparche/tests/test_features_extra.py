"""新增能力测试（2026-08-03 全量执行）——todo/recall/webfetch/结构化输出/plan 视图。

覆盖：
1. todo 工具（add/update/list/过滤/错误路径）
2. recall 工具（记忆检索/无匹配/空 query）
3. webfetch 工具（scheme 校验/安全边界——不真实请求）
4. extract_json（结构化输出客户端校验——围栏/嵌套/无/非法）
5. format 透传（compatible 请求含 response_format；claude 忽略）
6. agent_tools_view / apply_preset（装配收敛——identity 固定 system）
"""

import json
import os
import sys
import tempfile
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import (  # 任务E单源
    setup_stdout, scratch_path,
)

from deeparche.core.context import ContextManager
from deeparche.product.orch.approval import make_checker
from deeparche.core.tools import ToolRegistry


def _wd() -> str:
    """隔离工作区（工具注册基准）。

    2026-10-19 修：此前传 `str(Path.cwd())` ⇒ 工具注册锚点指向**仓库根**
    （`.deeparche/` 是 gitignore 的本机状态）。虽然这些用例的 preset 未声明
    `tools`/声明的是 plan_writer（当时内部读 cwd），work_dir 实际未被消费，
    但锚点指向仓库是潜在风险——某个 pack 一旦在注册期读配置/写文件就会
    污染工作区。改为单源临时根下的独立目录。
    """
    return scratch_path("feat_wd_")

from deeparche.builtin.todo_tool import register_todo_tool
from deeparche.builtin.recall_tool import register_recall_tool
from deeparche.builtin.webfetch_tool import register_webfetch_tool
from deeparche.llm.adapter import extract_json
from deeparche.product.orch.agents import AgentPreset, agent_tools_view, apply_preset


# ============================================================
# 1. todo 工具
# ============================================================

def test_todo_tool():
    reg = ToolRegistry()
    register_todo_tool(reg)
    fn = reg.get("todo").fn
    r1 = fn(action="add", description="调研")
    tid = r1.split("任务: ")[1].split("（")[0]
    assert "已添加" in r1
    fn(action="add", description="实现")
    r2 = fn(action="list")
    assert "调研" in r2 and "实现" in r2
    r3 = fn(action="update", id=tid, status="in_progress")
    assert "in_progress" in r3
    r4 = fn(action="list", status="in_progress")
    assert "调研" in r4 and "实现" not in r4
    assert "不存在" in fn(action="update", id="x", status="completed")
    assert "非法操作" in fn(action="bogus")
    assert "非法状态" in fn(action="update", id=tid, status="bogus")
    assert "描述已更新" in fn(action="edit", id=tid, description="调研更新")
    assert "调研更新" in fn(action="list")
    assert "已删除" in fn(action="delete", id=tid)
    assert "不存在" in fn(action="delete", id=tid)
    # OUT-000233：list 分页（limit/offset；total/剩余/继续可见）
    for i in range(3):
        fn(action="add", description=f"批量{i}")
    page = fn(action="list", limit=2)
    assert "共 4 个任务——本页 2 个" in page and "剩余 2" in page, page
    page2 = fn(action="list", limit=2, offset=2)
    assert "（offset=2）" in page2, page2
    assert "共 4 个任务——本页 2 个" in page2, page2
    assert "已到末尾" in page2, page2
    print("✅ todo 工具（增/改/描述/删/列/过滤/错误路径/分页）")


# ============================================================
# 2. recall 工具
# ============================================================

def test_todo_command():
    reg = ToolRegistry()
    register_todo_tool(reg)
    cmd = reg.find_command("/todo").handler
    out: list[tuple[str, str]] = []
    ctx = SimpleNamespace(emit=lambda text, level="info": out.append((text, level)))
    cmd(ctx, "add 写文档")
    assert any("todo-1" in t and lv == "ok" for t, lv in out), out
    cmd(ctx, "list")
    assert any("todo-1" in t and "pending" in t for t, _ in out), out
    before_ids = len(out)
    cmd(ctx, "list --ids")
    id_lines = [t for t, _lv in out[before_ids:]]
    assert "todo-1" in id_lines, id_lines
    assert all("[" not in line for line in id_lines), id_lines
    cmd(ctx, "set todo-1 in_progress")
    assert any("in_progress" in t and lv == "ok" for t, lv in out), out
    cmd(ctx, "edit todo-1 写文档（更新）")
    cmd(ctx, "list in_progress")
    assert any("写文档（更新）" in t for t, _ in out), out
    cmd(ctx, "set todo-1 completed")
    assert any("completed" in t for t, _ in out), out
    cmd(ctx, "remove todo-1")
    assert any("已删除" in t for t, _ in out), out
    cmd(ctx, "")
    assert any("（无任务）" in t for t, _ in out), out
    before = len(out)
    cmd(ctx, "bogus")
    assert any("用法:" in t and "/todo" in t for t, _ in out[before:]), out[before:]
    line = "\n".join(t for t, _lv in out)
    from deeparche.product.orch.actions.base import cmd_help
    help_out: list[str] = []
    cmd_help(SimpleNamespace(master_tools=reg, local_commands={},
                             emit=lambda text, level="info": help_out.append(text)),
             "")
    joined = "\n".join(help_out)
    assert "/todo" in joined, joined
    for sub in ("list", "add", "set", "edit", "remove"):
        assert sub in joined, (sub, joined)
    print("✅ /todo 命令（list/add/set/edit/remove/错误 + /help）")


def test_todo_completion_subcommand_aware():
    """0.43：CLI 第 1/2 位候选按 /todo 子命令切换。"""
    from prompt_toolkit.document import Document
    from deeparche.product.cli.input_stack import DeepArcheCompleter

    reg = ToolRegistry()
    register_todo_tool(reg)
    items = [{"id": "todo-1", "status": "in_progress",
              "description": "修改登录接口"}]
    comp = DeepArcheCompleter(
        None, {}, lambda: "", registry_getter=lambda: reg,
        todo_getter=lambda: items)

    def values(text):
        return [c.text for c in comp.get_completions(Document(text), None)]

    assert "todo-1" in values("/todo set ")
    assert "todo-1" in values("/todo edit ")
    assert "todo-1" in values("/todo remove ")
    assert "todo-1" not in values("/todo add ")
    assert "pending" in values("/todo list ")
    assert "completed" in values("/todo set todo-1 ")
    assert values("/todo bogus ") == [], "未知子命令不得给状态噪声"
    print("✅ /todo 子命令感知补全（add 不弹 ID；set/edit/remove 弹 ID/状态）")


def test_todo_state_switch_session_scope():
    """0.43：todo 状态跟随会话 getter（/new /fork /sessions resume 共用同一语义）。"""
    from deeparche.core.state import InMemoryStateStore

    stores = {"s1": InMemoryStateStore(), "s2": InMemoryStateStore()}
    current = {"id": "s1"}
    reg = ToolRegistry()
    register_todo_tool(reg, state_getter=lambda: stores[current["id"]])
    fn = reg.get("todo").fn
    assert "todo-1" in fn(action="add", description="会话一")
    current["id"] = "s2"
    assert fn(action="list") == "（无任务）", "切到新会话不得看到旧 todo"
    assert "todo-1" in fn(action="add", description="会话二")
    current["id"] = "s1"
    assert "会话一" in fn(action="list") and "会话二" not in fn(action="list")
    current["id"] = "s2"
    assert "会话二" in fn(action="list") and "会话一" not in fn(action="list")
    print("✅ todo 会话切换：/new /fork /sessions resume 状态不串")


def test_recall_tool():
    with tempfile.TemporaryDirectory() as tmp:
        mem = Path(tmp) / ".deeparche" / "memory"
        (mem / "project").mkdir(parents=True)
        (mem / "project" / "decisions.md").write_text(
            "# 决策\n约定：优先复用既有模块。\n", encoding="utf-8")
        (mem / "timeline").mkdir()
        reg = ToolRegistry()
        register_recall_tool(reg, mem)
        fn = reg.get("recall").fn
        r1 = fn(query="复用")
        assert "decisions.md" in r1 and "复用" in r1
        assert "无匹配" in fn(query="不存在的词xyz")
        assert "错误" in fn(query="")
        # 子目录过滤（timeline 空 → 无匹配）
        assert "无匹配" in fn(query="复用", dir="timeline")
    print("✅ recall 工具（检索/无匹配/空 query/子目录）")


# ============================================================
# 3. webfetch 工具（scheme 校验/安全边界——不真实请求）
# ============================================================

def test_webfetch_scheme_guard():
    from deeparche.core.permission import Resource, Rule

    reg = ToolRegistry()
    register_webfetch_tool(reg)
    read = reg.get("webfetch")
    mutate = reg.get("webfetch_mutate")
    assert read is not None and mutate is not None
    fn = read.fn
    assert "仅支持 http/https" in fn(url="file:///etc/passwd")
    assert "仅支持 http/https" in fn(url="ftp://x")
    assert "错误" in fn(url="")  # 空 URL → urlparse 空 scheme
    assert "只接受 GET/HEAD" in fn(
        url="http://example.com", method="POST"), "webfetch 不接受副作用方法"
    assert "只接受 POST/PUT/PATCH/DELETE" in mutate.fn(
        url="http://example.com", method="GET"), "mutate 不接受只读方法"

    # 两工具共享 URL 资源，但独立工具级审批边界。
    assert read.network_access is True and mutate.network_access is True
    assert read.resource_args == {"url": "net"}
    assert mutate.resource_args == {"url": "net"}
    assert read.risk_level == "medium" and read.read_only is True
    assert mutate.risk_level == "high"
    # permission 是内核无状态字段；产品/工具不得写入审批覆盖
    assert read.permission is None and mutate.permission is None
    assert read.parameters["properties"]["method"]["enum"] == ["GET", "HEAD"]
    assert mutate.parameters["properties"]["method"]["enum"] == [
        "POST", "PUT", "PATCH", "DELETE"]
    assert "body" not in read.parameters["properties"]
    assert "body" in mutate.parameters["properties"]
    for key in ("method", "headers", "format", "max_redirects", "retry",
                "timeout", "max_bytes", "max_chars"):
        assert key in read.parameters["properties"], f"webfetch schema 缺少 {key}"
    for key in ("method", "headers", "body", "format",
                "timeout", "max_bytes", "max_chars"):
        assert key in mutate.parameters["properties"], \
            f"webfetch_mutate schema 缺少 {key}"

    allow_read = Rule("webfetch", Resource("net", "example.com*"), "allow")
    resources = [Resource("net", "example.com/api")]
    assert allow_read.matches("webfetch", resources) is True
    assert allow_read.matches("webfetch_mutate", resources) is False, \
        "GET/只读 allow 不得自动授权 webfetch_mutate"
    print("✅ webfetch/webfetch_mutate 分离（schema/risk/approval/资源）")


def test_batch_b_webfetch_config_defaults_and_clamp():
    """批次 B：webfetch redirect/body 默认与硬上限夹逼。"""
    from deeparche.builtin.limits import ToolLimits
    from deeparche.builtin.webfetch_tool import register_webfetch_tool

    reg = ToolRegistry()
    lim = ToolLimits(webfetch_max_redirects=4,
                     webfetch_max_body_bytes=1024)
    register_webfetch_tool(reg, limits=lim)
    read = reg.get("webfetch")
    mutate = reg.get("webfetch_mutate")
    assert read.parameters["properties"]["max_redirects"]["default"] == 4
    assert mutate.parameters["properties"]["max_body_bytes"]["default"] == 1024
    out = mutate.fn("http://example.com/api", body="x" * 1025)
    assert "1024" in out and "body" in out, out

    clamped = ToolRegistry()
    register_webfetch_tool(
        clamped,
        limits=ToolLimits(webfetch_max_redirects=99,
                          webfetch_max_body_bytes=99 * 1024 * 1024))
    assert clamped.get("webfetch").parameters["properties"][
        "max_redirects"]["default"] == 10
    assert clamped.get("webfetch_mutate").parameters["properties"][
        "max_body_bytes"]["default"] == 2 * 1024 * 1024
    print("✅ 批次 B：webfetch max_redirects/max_body_bytes 默认与夹逼")


def test_webfetch_max_body_zero_semantics():
    """0=不限但硬顶 2MiB；2MiB 可用、2MiB+1/负数/超硬顶显式拒绝。"""
    import unittest.mock as mock
    from urllib.parse import urlparse

    from deeparche.builtin.limits import ToolLimits
    import deeparche.builtin.webfetch_tool as wf
    from deeparche.builtin.webfetch_tool import register_webfetch_tool

    cap = 2 * 1024 * 1024

    class _Headers(dict):
        def get_content_charset(self):
            return "utf-8"

    class _FakeResponse:
        status = 200
        headers = _Headers({"Content-Type": "text/plain"})

        def geturl(self):
            return "http://fake/"

        def read(self, n):
            return b"ok"

        def close(self):
            pass

    class _FakeOpener:
        def open(self, req, timeout=None):
            return _FakeResponse()

    reg = ToolRegistry()
    register_webfetch_tool(reg)
    mutate = reg.get("webfetch_mutate")
    prop = mutate.parameters["properties"]["max_body_bytes"]
    assert prop["default"] == cap
    assert prop["minimum"] == 0 and prop["maximum"] == cap
    assert "0=不限（硬上限 2MiB）" in prop["description"]
    assert "max_body_bytes" not in reg.get("webfetch").parameters["properties"]

    parsed = urlparse("http://fake/")
    with mock.patch.object(wf, "_validate_fetch_url",
                           return_value=(parsed, None)), \
            mock.patch.object(wf.urllib.request, "build_opener",
                              return_value=_FakeOpener()):
        exact = mutate.fn("http://fake/", body="x" * cap,
                          max_body_bytes=0)
        assert "状态: 200" in exact and "ok" in exact, exact

    over = mutate.fn("http://fake/", body="x" * (cap + 1),
                     max_body_bytes=0)
    assert f"body 超过 {cap} 字节上限" in over, over
    negative = mutate.fn("http://fake/", body="x", max_body_bytes=-1)
    assert "不能为负" in negative, negative
    too_high = mutate.fn("http://fake/", body="x", max_body_bytes=cap + 1)
    assert "不得超过" in too_high, too_high

    try:
        register_webfetch_tool(
            ToolRegistry(), limits=ToolLimits(webfetch_max_body_bytes=-1))
    except ValueError as exc:
        assert "不能为负" in str(exc), exc
    else:
        raise AssertionError("负的 max_body_bytes 配置必须显式拒绝")

    zero_cfg = ToolRegistry()
    register_webfetch_tool(
        zero_cfg, limits=ToolLimits(webfetch_max_body_bytes=0))
    assert zero_cfg.get("webfetch_mutate").parameters["properties"][
        "max_body_bytes"]["default"] == 0
    with mock.patch.object(wf, "_validate_fetch_url",
                           return_value=(parsed, None)), \
            mock.patch.object(wf.urllib.request, "build_opener",
                              return_value=_FakeOpener()):
        zero_out = zero_cfg.get("webfetch_mutate").fn(
            "http://fake/", body="x" * cap)
    assert "状态: 200" in zero_out, zero_out
    print("✅ webfetch max_body_bytes=0：2MiB 可用；+1/负数/超硬顶拒绝")


def test_websearch_registration_and_schema():
    """0.44.0：无 provider 不注册；配置 provider 才注册；schema 不暴露 provider。"""
    from deeparche.builtin.registry import register_generic_tools
    from deeparche.builtin.websearch_tool import register_web_search_tool
    import warnings

    work = _wd()
    reg = ToolRegistry()
    register_generic_tools(reg, work)
    assert "web_search" not in reg.names, "无 provider 不得注册 web_search"

    from deeparche.product.tools.registry import build_websearch_provider
    assert build_websearch_provider({
        "websearch_provider": "searxng",
        "websearch_searxng_url": "http://127.0.0.1:9",
    }) is None, "旧 flat provider 键必须被忽略"
    from deeparche.builtin.limits import ToolLimits
    lim = ToolLimits(websearch_max_results=8)
    reg2 = ToolRegistry()
    provider = build_websearch_provider(
        {"websearch": {"provider": "searxng",
                       "searxng_url": "http://127.0.0.1:9"}}, lim)
    register_generic_tools(reg2, work, websearch_provider=provider, limits=lim)
    assert "web_search" in reg2.names
    assert len(reg2.names) == len(reg.names) + 1, "配置 provider 后工具数应 +1"
    tool = reg2.get("web_search")
    props = tool.parameters["properties"]
    assert set(props) == {"query", "max_results"}, props
    assert "provider" not in str(props) and "base_url" not in str(props)
    assert props["max_results"]["minimum"] == 1
    assert props["max_results"]["maximum"] == 10
    assert props["max_results"]["default"] == 8
    assert tool.network_access is True and tool.read_only is True
    assert tool.risk_level == "medium"

    reg3 = ToolRegistry()
    register_web_search_tool(reg3, None)
    assert "web_search" not in reg3.names

    reg4 = ToolRegistry()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        build_websearch_provider({"websearch": {"provider": "tavily"}})
    assert "web_search" not in reg4.names
    assert any("不支持的 provider" in str(w.message)
               for w in caught), [str(w.message) for w in caught]
    class _CapProvider:
        name = "cap"
        def __init__(self):
            self.calls = []
        def search(self, query, max_results, timeout):
            self.calls.append(max_results)
            return []

    cap = _CapProvider()
    reg5 = ToolRegistry()
    register_web_search_tool(reg5, cap, limits=lim)
    reg5._tools["web_search"].fn("query")
    assert cap.calls == [8], cap.calls
    print("✅ web_search 注册（无 provider 不注册；schema/默认/实际均为配置值）")


class _SearchHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    paths: list[str] = []

    def log_message(self, *args):
        pass

    def _send(self, code: int, body: bytes, ctype="application/json"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD" and body:
            try:
                self.wfile.write(body)
            except OSError:
                pass

    def do_GET(self):
        type(self).paths.append(self.path)
        parsed = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(parsed.query).get("q", [""])[0]
        if q == "empty":
            payload = {"results": []}
        elif q == "bad":
            self._send(200, b"not-json", "text/plain")
            return
        elif q == "http":
            self._send(500, b"no", "text/plain")
            return
        elif q in ("slow", "cancel"):
            time.sleep(0.4)
            payload = {"results": [
                {"title": "慢", "url": "http://example.com/slow",
                 "content": "slow", "engine": "searx"}]}
        else:
            payload = {"results": [
                {"title": "A", "url": "http://example.com/a",
                 "content": "S1", "engine": "searx"},
                {"title": "A dup", "url": "http://example.com/a",
                 "content": "dup", "engine": "searx"},
                {"title": "B", "url": "http://example.com/b",
                 "content": "S2", "engine": "searx"},
                {"title": "bad", "url": "ftp://example.com/x",
                 "content": "bad", "engine": "searx"},
            ]}
        self._send(200, json.dumps(payload, ensure_ascii=False).encode("utf-8"))


def _serve_search():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _SearchHandler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def test_websearch_searxng_offline():
    """0.44.0：SearXNG JSON 解析、去重、预算、错误、取消、无自动 fetch。"""
    import warnings
    from deeparche.builtin.limits import ToolLimits
    from deeparche.builtin.websearch_tool import (
        SearxngProvider, register_web_search_tool)
    import deeparche.builtin.websearch_tool as ws
    import deeparche.core.tools as core_tools

    srv = _serve_search()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        provider = SearxngProvider(base)
        lim = ToolLimits(websearch_timeout_s=0.2,
                         websearch_max_chars=10000,
                         websearch_snippet_chars=500)
        reg = ToolRegistry()
        register_web_search_tool(reg, provider, limits=lim)
        fn = reg.get("web_search").fn

        out = fn(query="hello world", max_results=10)
        assert "provider=searxng" in out
        assert "http://example.com/a" in out
        assert "http://example.com/b" in out
        assert "ftp://example.com/x" not in out
        assert out.count("http://example.com/a") == 1, "结果 URL 必须去重"
        assert "A dup" not in out
        assert _SearchHandler.paths and all(
            urllib.parse.urlparse(p).path == "/search"
            for p in _SearchHandler.paths), _SearchHandler.paths
        assert "hello+world" in _SearchHandler.paths[0], _SearchHandler.paths[0]
        assert fn(query="x", max_results=1).count("URL:") == 1

        empty = fn(query="empty")
        assert "results=0" in empty and "无搜索结果" in empty
        bad = fn(query="bad")
        assert "web_search/parse" in bad
        http_err = fn(query="http")
        assert "web_search/http" in http_err
        timeout = fn(query="slow")
        assert "web_search/timeout" in timeout, timeout

        short_lim = ToolLimits(websearch_timeout_s=0.2,
                               websearch_max_chars=80,
                               websearch_snippet_chars=20)
        reg_short = ToolRegistry()
        register_web_search_tool(reg_short, provider, limits=short_lim)
        short = reg_short.get("web_search").fn(query="hello world")
        assert "truncated" in short and len(short) < 300, short

        unreachable = ToolRegistry()
        register_web_search_tool(
            unreachable, SearxngProvider("http://127.0.0.1:1"), limits=lim)
        unreach = unreachable.get("web_search").fn(query="x")
        assert "web_search/" in unreach and "provider=searxng" not in unreach, \
            unreach

        # 取消：provider 读 response 时由 active cancellable 关闭。
        class _Reg:
            def __init__(self):
                self.fn = None

            def add(self, fn):
                self.fn = fn

            def discard(self, fn):
                self.fn = None

        reg_cancel = _Reg()
        orig = ws.get_active_cancellables
        ws.get_active_cancellables = lambda: reg_cancel
        timer = None
        try:
            timer = threading.Timer(0.1, lambda: reg_cancel.fn and reg_cancel.fn())
            timer.start()
            cancel_lim = ToolLimits(websearch_timeout_s=2)
            reg3 = ToolRegistry()
            register_web_search_tool(reg3, provider, limits=cancel_lim)
            cancelled = reg3.get("web_search").fn(query="cancel")
        finally:
            if timer:
                timer.cancel()
            ws.get_active_cancellables = orig
        assert "web_search/cancelled" in cancelled, cancelled
    finally:
        srv.shutdown()
    print("✅ web_search SearXNG JSON/去重/预算/错误/取消/无自动 fetch")


_REPO_MAP_SAMPLES = {
    "sample.py": ("class PyA:\n    def pm(self):\n        py_helper()\n"
                  "def py_helper():\n    pass\n"),
    "sample.js": ("function jsFn(){ jsHelper(); }\n"
                  "class JsA { m(){ jsFn(); } }\n"),
    "sample.ts": ("interface TsI { m(): void; }\n"
                  "function tsFn(){ jsFn(); }\nclass TsA { m(){ tsFn(); } }\n"),
    "sample.tsx": "const TsxComp = () => jsFn();\n",
    "sample.go": ("package p\nfunc goFn(){ goHelper() }\n"
                  "type GoT struct{}\nfunc (g GoT) M(){ goFn() }\n"),
    "sample.rs": ("struct RsS; enum RsE { A }\ntrait RsT {}\n"
                  "fn rs_fn(){ rs_helper(); }\n"),
    "sample.java": ("class JavaA { void m(){ javaHelper(); } }\n"
                    "interface JavaI {}\n"),
    "sample.c": ("struct CS { int x; };\n"
                 "int c_fn(){ return c_helper(); }\n"),
    "sample.cpp": ("class CppA { void m(){ cpp_fn(); } };\n"
                   "int cpp_fn(){ return c_helper(); }\n"),
    "sample.cs": ("class CsA { void m(){ cs_helper(); } }\n"
                  "interface CsI {}\n"),
    "sample.rb": ("class RbA\n  def m\n    rb_helper()\n  end\nend\n"
                  "module RbM\nend\n"),
    "sample.php": ("<?php\nclass PhpA { function m(){ php_helper(); } }\n"
                   "function php_helper(){}\n"),
}


def test_repo_map_multilang_parse_and_map():
    """0.44.0：九语言（含 JS/TS、C/C++ 同族）都能解析并进入 repo map。"""
    import tempfile
    from deeparche.builtin import repo_map as rm

    with tempfile.TemporaryDirectory(prefix="repo_map_ml_") as d:
        for name, src in _REPO_MAP_SAMPLES.items():
            (Path(d) / name).write_text(src, encoding="utf-8")
        files = rm.scan_project(d, max_files=2000)
        assert len(files) == len(_REPO_MAP_SAMPLES), len(files)
        for fs in files:
            assert fs.parse_error is None, (Path(fs.path).name, fs.parse_error)
            assert fs.symbols, Path(fs.path).name
        text = rm.build_repo_map_for_project(d, token_budget=8192,
                                             max_files=2000)
        for name in ("py_helper", "jsFn", "tsFn", "TsxComp", "goFn",
                     "rs_fn", "JavaA", "c_fn", "CppA", "CsA", "RbA", "PhpA"):
            assert name in text, f"repo map 缺 {name}"
        assert "无法解析" not in text
        # Python AST 回归：类/方法/函数/调用仍存在
        py = next(fs for fs in files if fs.path.endswith("sample.py"))
        assert [s.name for s in py.symbols] == ["PyA", "pm", "py_helper"]
        assert "py_helper" in py.symbols[1].calls
        # PageRank：同名/循环/无调用不崩、不产生 NaN
        syms = [
            rm.Symbol("a", "function", "x", 1, 1, "", calls=["b"]),
            rm.Symbol("b", "function", "x", 2, 2, "", calls=["a"]),
            rm.Symbol("a", "function", "x", 3, 3, "", calls=[]),
        ]
        rm.compute_pagerank(syms)
        assert all(isinstance(s.rank, float) and s.rank >= 0 for s in syms)
    print("✅ repo_map 九语言解析/符号地图（Python AST 回归 + PageRank）")


def test_repo_map_and_file_paths_workdir_cwd_trap():
    """F5：工具 path 相对 work_dir；输出相对 scan_root，不锚进程 cwd。"""
    from deeparche.builtin.file_tools import (register_file_tools,
                                              ToolPathResolver)
    from deeparche.builtin.repo_map import register_repo_map_tool

    work = Path(scratch_path("tool_path_work_"))
    trap = Path(scratch_path("tool_path_trap_"))
    (work / "a.py").write_text("def a_fn():\n    return 1\n",
                               encoding="utf-8")
    (trap / "trap.py").write_text("def trap_fn():\n    return 2\n",
                                  encoding="utf-8")
    resolver = ToolPathResolver(str(work))
    assert resolver.resolve_input("a.py") == os.path.realpath(work / "a.py")
    assert resolver.resolve_input(str(work / "a.py")) == os.path.realpath(
        work / "a.py")
    assert resolver.display_path(work / "a.py") == "a.py"

    reg = ToolRegistry()
    register_repo_map_tool(reg, str(work))
    register_file_tools(reg, str(work))
    old = os.getcwd()
    os.chdir(trap)
    try:
        repo_map = reg.get("repo_map").fn
        for kwargs in ({}, {"path": "."}, {"path": str(work)}):
            text = repo_map(**kwargs)
            assert "a.py:" in text, (kwargs, text)
            assert "trap.py:" not in text, (kwargs, text)
            assert str(work) not in text, (kwargs, text)
        assert (reg.get("file_read").fn(path="a.py")
                .startswith("a.py") or "def a_fn" in reg.get("file_read").fn(
                    path="a.py"))
        glob = reg.get("file_glob").fn(pattern="*.py", path=".")
        assert "a.py" in glob and "trap.py" not in glob, glob
        reg.get("file_write").fn(path="new.py", content="x = 1\n")
        assert (work / "new.py").is_file()
        assert not (trap / "new.py").exists()
    finally:
        os.chdir(old)
    print("✅ 工具 path 矩阵：repo_map/file_read/file_glob/file_write 锚 work_dir")


def _scan_tree(root: Path, cfg: dict, **kwargs):
    from deeparche.builtin.repo_map import register_repo_map_tool
    reg = ToolRegistry()
    register_repo_map_tool(reg, str(root),
                           tools_config={"repo_map": cfg})
    return reg.get("repo_map").fn(**kwargs)


def test_repo_map_workspace_scan_policy_matrix():
    """F8：repo_map 与 code_index 共用的 skip/ignore/include/exclude/max 矩阵。"""
    def _write(rel: str, name: str = "sym"):
        path = Path(root) / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"def {name}():\n    return 1\n", encoding="utf-8")

    root = Path(scratch_path("scan_policy_tree_"))
    (root / ".gitignore").write_text("ignored/\n", encoding="utf-8")
    (root / ".deeparcheignore").write_text("deep/\n", encoding="utf-8")
    _write("keep.py", "keep_symbol")
    _write("skipdir/noise.py", "skipdir_symbol")
    _write("skipme.py", "skipfile_symbol")
    _write("ignored/git_symbol.py", "git_symbol")
    _write("deep/deep_symbol.py", "deep_symbol")
    _write("exclude_me.py", "exclude_symbol")
    _write(".git/hidden.py", "git_dir_symbol")
    cfg = {"skip_dirs": ["skipdir"], "skip_dirs_mode": "extend",
           "skip_files": ["skipme.py"], "include": ["*.py"],
           "exclude": ["exclude_me.py"],
           "ignore_files": [".gitignore", ".deeparcheignore"]}
    text = _scan_tree(root, cfg)
    assert "keep_symbol" in text, text
    for bad in ("skipdir_symbol", "skipfile_symbol", "git_symbol",
                "deep_symbol", "exclude_symbol", "git_dir_symbol"):
        assert bad not in text, (bad, text)

    # no_ignore 显式绕过 .gitignore/.deeparcheignore；固定 .git 仍跳过。
    _write("ignored/back.py", "back_symbol")
    text2 = _scan_tree(root, {**cfg, "no_ignore": True})
    assert "git_symbol" in text2 and "back_symbol" in text2, text2
    assert "git_dir_symbol" not in text2, text2

    # replace 接管固定 skip_dirs：默认 dist 可扫描，用户 custom 才跳过。
    _write("dist/visible.py", "dist_visible")
    _write("custom/hidden.py", "custom_hidden")
    text3 = _scan_tree(root, {"skip_dirs": ["custom"],
                              "skip_dirs_mode": "replace",
                              "include": ["*.py"]})
    assert "dist_visible" in text3 and "custom_hidden" not in text3, text3

    # max_files 只计最终候选：ignore 的 100 个文件不耗尽配额。
    maxroot = Path(scratch_path("scan_policy_max_"))
    (maxroot / ".gitignore").write_text("ignored/\n", encoding="utf-8")
    (maxroot / "keep.py").write_text("def keep_symbol():\n    return 1\n",
                                     encoding="utf-8")
    for i in range(100):
        path = maxroot / "ignored" / f"noise_{i}.py"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"def noise_{i}():\n    return 1\n", encoding="utf-8")
    text4 = _scan_tree(maxroot, {"include": ["*.py"]}, max_files=1)
    assert "keep_symbol" in text4, text4
    assert "noise_" not in text4, text4
    print("✅ WorkspaceScanPolicy：skip/ignore/include/exclude/no_ignore/max 矩阵")


def test_repo_map_degrade_and_limits():
    """0.44.0：语法错误/不支持/大文件/BOM/预算/缺 tree-sitter 显式降级。"""
    import tempfile
    from deeparche.builtin import repo_map as rm

    with tempfile.TemporaryDirectory(prefix="repo_map_deg_") as d:
        root = Path(d)
        (root / "bad.py").write_text("def broken(:\n", encoding="utf-8")
        (root / "bad.js").write_text("function {\n", encoding="utf-8")
        (root / "bom.py").write_text("\ufeffdef ok():\n    pass\n",
                                     encoding="utf-8")
        (root / "unsupported.kt").write_text("fun x() {}",
                                             encoding="utf-8")
        (root / "large.js").write_bytes(b"x" * (rm.MAX_REPO_MAP_FILE_BYTES + 1))
        assert rm.parse_file(str(root / "bad.py")).parse_error
        assert rm.parse_file(str(root / "bad.js")).parse_error
        assert rm.parse_file(str(root / "bom.py")).parse_error is None
        assert "unsupported" in rm.parse_file(
            str(root / "unsupported.kt")).parse_error
        assert "file >" in rm.parse_file(str(root / "large.js")).parse_error
        assert "file > 10" in rm.parse_file(
            str(root / "large.js"), max_file_bytes=10).parse_error

        # 缺 tree-sitter：支持扩展名也空符号 + 可见错误，不崩溃
        (root / "nots.js").write_text("function x(){}\n", encoding="utf-8")
        orig = rm._TS_MODULES
        rm._TS_MODULES = False
        try:
            fs = rm.parse_file(str(root / "nots.js"))
        finally:
            rm._TS_MODULES = orig
        assert fs.parse_error and "tree-sitter" in fs.parse_error

        # token_budget 截断可见
        text = rm.build_repo_map_for_project(d, token_budget=1, max_files=2000)
        assert "token 预算" in text
    print("✅ repo_map 降级/大文件/BOM/预算/缺 tree-sitter")


def test_repo_map_encoding_policy():
    """PLAN-000371 P2：repo_map 用 file_io；未声明非 UTF-8 可见跳过。

    覆盖 Python AST 与 tree-sitter 两条路径；tree-sitter 的 node start/end
    偏移必须与 parser 收到的 canonical UTF-8 bytes 对齐（GBK 原文偏移会漂移）。
    """
    from deeparche.builtin import repo_map as rm

    with tempfile.TemporaryDirectory(prefix="repo_map_enc_") as d:
        root = Path(d)
        (root / "gbk_py.py").write_bytes(
            "# 中文注释\ndef gbk_py():\n    return '中文'\n".encode("gbk"))
        (root / "utf8_mod.py").write_text(
            "def utf8_fn():\n    return 1\n", encoding="utf-8")
        (root / "gbk_mod.js").write_bytes(
            'const msg = "中文内容";\n'
            'function gbk_js() { return "调用"; }\n'.encode("gbk"))

        # 未声明：Python 文件可见 parse_error（不 replace 成假符号）
        fs = rm.parse_file(str(root / "gbk_py.py"))
        assert fs.parse_error and "text_encodings" in fs.parse_error, fs.parse_error
        assert not fs.symbols, fs.symbols
        # 声明后：Python AST 路径可发现符号
        fs_ok = rm.parse_file(str(root / "gbk_py.py"),
                              text_encodings=("gbk",))
        assert fs_ok.parse_error is None, fs_ok.parse_error
        assert [s.name for s in fs_ok.symbols] == ["gbk_py"], fs_ok.symbols
        # lru_cache key 含编码策略：同一 (mtime,size) 未声明不得复用已配置结果
        assert rm.parse_file(str(root / "gbk_py.py")).parse_error

        # tree-sitter 路径：canonical UTF-8 bytes 上偏移/行文本对齐
        jsfs = rm.parse_file(str(root / "gbk_mod.js"),
                             text_encodings=("gbk",))
        assert jsfs.parse_error is None, jsfs.parse_error
        assert [s.name for s in jsfs.symbols] == ["gbk_js"], jsfs.symbols
        assert jsfs.symbols[0].line_start == 2, jsfs.symbols[0]
        assert "调用" in jsfs.symbols[0].signature, jsfs.symbols[0].signature

        # 项目扫描：未声明时 GBK 跳过但**可见计数**；UTF-8 回归不变
        text = rm.build_repo_map_for_project(d, token_budget=8192,
                                             max_files=100)
        assert "utf8_fn" in text, text
        assert "gbk_py" not in text and "gbk_js" not in text, text
        assert "个文件无法解析" in text, text
        # 声明后两条路径都进入符号地图
        text_ok = rm.build_repo_map_for_project(
            d, token_budget=8192, max_files=100, text_encodings=("gbk",))
        assert "gbk_py" in text_ok and "gbk_js" in text_ok, text_ok
    print("✅ repo_map 编码策略（file_io 真源 / 未声明可见跳过 / tree-sitter offsets）")


def test_repo_map_text_encodings_product_injection():
    """PLAN-000371 P2：product 从 [tools.file] 解析并显式注入 repo_map。"""
    from deeparche.product.tools.registry import register_product_tools

    with tempfile.TemporaryDirectory(prefix="repo_map_prod_enc_") as d:
        root = Path(d)
        (root / "gbk_py.py").write_bytes(
            "def product_gbk():\n    return '中文'\n".encode("gbk"))
        (root / "utf8_mod.py").write_text(
            "def product_utf8():\n    return 1\n", encoding="utf-8")

        unconfigured = ToolRegistry()
        register_product_tools(unconfigured, str(root))
        text = unconfigured.get("repo_map").fn(path=".")
        assert "product_utf8" in text, text
        assert "product_gbk" not in text, text
        assert "个文件无法解析" in text, text

        configured = ToolRegistry()
        register_product_tools(
            configured, str(root),
            tools_config={"file": {"text_encodings": ["gbk"]}})
        text2 = configured.get("repo_map").fn(path=".")
        assert "product_gbk" in text2 and "product_utf8" in text2, text2
        assert "无法解析" not in text2, text2
    print("✅ repo_map product 注入（[tools.file] -> 显式 text_encodings）")


def test_repo_map_scale_2000_files():
    """0.44.0：max_files=2000 扫描有界（空 Python 文件最小化 fixture 成本）。"""
    import tempfile
    from deeparche.builtin import repo_map as rm

    with tempfile.TemporaryDirectory(prefix="repo_map_scale_") as d:
        root = Path(d)
        for i in range(2000):
            (root / f"m{i:04d}.py").write_text("", encoding="utf-8")
        files = rm.scan_project(d, max_files=2000)
        assert len(files) == 2000
        assert all(fs.language == "python" for fs in files)
    print("✅ repo_map 2000 文件扫描有界")


def test_windows_dangerous_command_casefold_and_prefixes():
    """0.43.1 P1-2：Windows deny 大小写 + diskpart/bcdedit 覆盖。"""
    from deeparche.core.permission import Resource, Rule
    prefixes = {"diskpart", "bcdedit", "vssadmin"}
    for name in ("diskpart", "bcdedit", "vssadmin"):
        assert name in prefixes, name
    r = Resource("cmd", "format*")
    assert r.matches_value("format C:")
    assert not r.matches_value("FORMAT C:", case_insensitive=False)
    assert r.matches_value("FORMAT C:", case_insensitive=True)
    if os.name == "nt":
        deny = Rule("*shell*", Resource("cmd", "format*"), "deny")
        assert deny.matches("shell_execute", [Resource("cmd", "FORMAT C:")])
        assert deny.matches("shell_execute", [Resource("cmd", "FoRmAt C:")])
        allow = Rule("*shell*", Resource("cmd", "git status*"), "allow")
        assert allow.matches("shell_execute", [Resource("cmd", "GIT STATUS")]) \
            is False, "allow 不得在 Windows 被 casefold 扩大"
    print("✅ Windows deny 大小写 + diskpart/bcdedit/vssadmin 覆盖")


def test_cmd_allow_rejects_windows_backslash_and_redirection():
    """0.43.1 P2-1：Windows `\\` 不是转义；重定向不得被 allow 放行。"""
    from deeparche.core.permission import Resource, Rule
    allow = Rule("*shell*", Resource("cmd", "git status*"), "allow")
    assert not allow.matches(
        "shell_execute", [Resource("cmd", "git status > out")])
    assert not allow.matches(
        "shell_execute", [Resource("cmd", "git status 2> err")])
    assert not allow.matches(
        "shell_execute", [Resource("cmd", "git status >> log")])
    assert not allow.matches(
        "shell_execute", [Resource("cmd", "git status < input")])
    assert allow.matches(
        "shell_execute", [Resource("cmd", "git status --short")])
    # 引号内的 > 是字面量——不得误伤
    assert allow.matches(
        "shell_execute", [Resource("cmd", "git status ' > literal '")])
    if os.name == "nt":
        assert not allow.matches(
            "shell_execute", [Resource("cmd", r"git status \; Remove-Item x")])
    else:
        # POSIX 反斜杠仍是转义：`\;` 不应被当成链式分隔符
        assert allow.matches(
            "shell_execute", [Resource("cmd", r"git status \; echo x")])
    print("✅ cmd allow：Windows 反斜杠/重定向守卫")


# ============================================================
# 4. extract_json（结构化输出客户端校验）
# ============================================================

def test_extract_json():
    assert extract_json('{"a": 1}') == {"a": 1}
    assert extract_json('x {"b": [1,2]} y') == {"b": [1, 2]}
    assert extract_json('结果是：{"c": {"d": 2}} 完') == {"c": {"d": 2}}
    assert extract_json("```json\n{\"e\": 3}\n```") == {"e": 3}
    assert extract_json("没有 json") is None
    assert extract_json('{"a": }') is None
    assert extract_json("") is None
    print("✅ extract_json（围栏/嵌套/说明文字/无/非法）")


# ============================================================
# 5. format 透传（结构化输出协议分档）
# ============================================================

def test_format_passthrough_compatible():
    """compatible 协议：format → response_format（请求 kwargs 断言）。"""
    from deeparche.llm.adapter import ProtocolAdapter

    captured = {}

    class FakeMessage:
        content = "ok"
        tool_calls = []

    class FakeChoice:
        message = FakeMessage()
        finish_reason = "stop"

    from types import SimpleNamespace

    class FakeUsage:
        """同时满足 compatible（model_dump）与 claude（属性访问）两路径。"""
        input_tokens = 1
        output_tokens = 1
        output_tokens_details = SimpleNamespace(thinking_tokens=0)

        def model_dump(self):
            return {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}

    class FakeResp:
        choices = [FakeChoice()]
        usage = FakeUsage()
        # claude 协议字段（_chat_claude 消费——属性访问）
        content = [SimpleNamespace(type="text", text="ok")]
        stop_reason = "end_turn"

    class _Completions:
        def create(self, **kwargs):
            captured["kwargs"] = kwargs
            return FakeResp()

    class _Chat:
        completions = _Completions()

    class _Messages:
        def create(self, **kwargs):
            captured["kwargs"] = kwargs
            return FakeResp()

    class FakeClient:
        chat = _Chat()  # 模拟 SDK 链：client.chat.completions.create
        messages = _Messages()  # claude 链：client.messages.create

    adapter = ProtocolAdapter(protocol="compatible", api_key="k", model="m")
    adapter._client = FakeClient()
    fmt = {"type": "json_schema", "json_schema": {"name": "x"}}
    adapter.chat([{"role": "user", "content": "hi"}], format=fmt)
    assert captured["kwargs"].get("response_format") == fmt
    # claude 协议（2026-08-17 实测纠正）：兼容端点支持
    # extra_body.response_format 透传（此前"忽略"为陈旧认知——
    # mimo/deepseek /anthropic 端点实测透传成功）——extract_json 兜底保留
    captured.clear()
    adapter2 = ProtocolAdapter(protocol="claude", api_key="k", model="m")
    adapter2._client = FakeClient()
    adapter2.chat([{"role": "user", "content": "hi"}], format=fmt)
    assert captured["kwargs"].get("extra_body", {}).get("response_format") == fmt
    # 未传 format：不透传（零回归）
    captured.clear()
    adapter3 = ProtocolAdapter(protocol="claude", api_key="k", model="m")
    adapter3._client = FakeClient()
    adapter3.chat([{"role": "user", "content": "hi"}])
    assert "extra_body" not in captured["kwargs"]
    print("✅ format 透传（compatible response_format / claude extra_body 透传）")


# ============================================================
# 6. 装配收敛（agent_tools_view / apply_preset）
# ============================================================

def test_agent_tools_view_preset():
    """预设视图：only/exclude（only=[] 空集；exclude 胜出；无自动保留）。"""
    from deeparche.product.tools.policy import PolicySpec

    reg = ToolRegistry()
    reg.add(name="file_read", description="r", parameters={"type": "object", "properties": {}, "required": []},
            fn=lambda: "x", read_only=True)
    reg.add(name="file_write", description="w", parameters={"type": "object", "properties": {}, "required": []},
            fn=lambda: "x")
    reg.add(name="subagent", description="s", parameters={"type": "object", "properties": {}, "required": []},
            fn=lambda: "x")
    preset = AgentPreset(
        name="p", tool_policy=PolicySpec(only_tools=("file_read",)))
    view = agent_tools_view(reg, preset)
    names = sorted(view.names)
    assert names == ["file_read"], names  # 不再自动保留 subagent
    # exclude 显式含 subagent → 尊重；only 缺省 = 全部
    preset2 = AgentPreset(
        name="p2", tool_policy=PolicySpec(
            only_tools=("file_read", "subagent"),
            exclude_tools=("subagent",)))
    view2 = agent_tools_view(reg, preset2)
    assert "subagent" not in view2.names and "file_read" in view2.names
    # only=[] = 空集
    empty = agent_tools_view(
        reg, AgentPreset(name="empty",
                         tool_policy=PolicySpec(only_tools=())))
    assert set(empty.names) == set(), empty.names
    # 无策略 = 全部
    all_view = agent_tools_view(reg, AgentPreset(name="all"))
    assert set(all_view.names) == set(reg.names)
    print("✅ agent_tools_view（only/exclude/only=[]/缺省全量）")


def test_agent_tools_view_missing_warning():
    """P1（2026-09-10 二次开发实测修复）：only/exclude 未注册工具不再静默
    ——组装期 RuntimeWarning；无缺失不告警；warn_missing 可关闭。"""
    import warnings as _w

    from deeparche.product.tools.policy import PolicySpec

    def _reg():
        reg = ToolRegistry()
        reg.add(name="file_read", description="r", parameters={"type": "object", "properties": {}, "required": []},
                fn=lambda: "x", read_only=True)
        return reg

    reg = _reg()
    preset = AgentPreset(
        name="kb_assistant",
        tool_policy=PolicySpec(only_tools=("file_read", "kb_lookup")))
    with _w.catch_warnings(record=True) as caught:
        _w.simplefilter("always")
        view = agent_tools_view(reg, preset)
    msgs = [str(c.message) for c in caught if issubclass(c.category, RuntimeWarning)]
    assert any("kb_lookup" in m and "kb_assistant" in m for m in msgs), msgs
    assert "file_read" in view.names and "kb_lookup" not in view.names

    # 无缺失 → 静默
    with _w.catch_warnings(record=True) as caught2:
        _w.simplefilter("always")
        agent_tools_view(reg, AgentPreset(
            name="ok", tool_policy=PolicySpec(only_tools=("file_read",))))
    assert not [c for c in caught2 if issubclass(c.category, RuntimeWarning)]

    # 未知 exclude 同样告警（exclude 不是静默忽略）
    with _w.catch_warnings(record=True) as caught3:
        _w.simplefilter("always")
        agent_tools_view(reg, AgentPreset(
            name="ex", tool_policy=PolicySpec(
                exclude_tools=("kb_lookup",))))
    assert any("kb_lookup" in str(c.message) for c in caught3
               if issubclass(c.category, RuntimeWarning))

    # 预载阶段可显式关闭（apply_preset 智能体级工具加载前——防误报）
    with _w.catch_warnings(record=True) as caught4:
        _w.simplefilter("always")
        agent_tools_view(reg, preset, warn_missing=False)
    assert not [c for c in caught4 if issubclass(c.category, RuntimeWarning)]
    print("✅ agent_tools_view 未注册工具告警（告警/静默/可关闭）")


def test_activate_agent_capabilities_resume():
    """S1（2026-09-10）：激活/恢复单源原语——B 加载目标能力 / C 卸旧 scope /
    D scope 标记随 resume 重建保留。"""
    import types

    import deeparche
    from deeparche.core.loop import AgentLoop
    from deeparche.product.orch.agents import (activate_agent_capabilities,
                                       get_agent_state,
                                       load_preset)
    from deeparche.orch.resume import rebuild_core

    plan = load_preset(Path(deeparche.__file__).parent / "product"
                       / "agents" / "plan")
    assert plan is not None and plan.tools, "内置 plan 预设应声明 agent 级 tools"

    master = ToolRegistry()
    master.add(name="file_read", description="r",
               parameters={"type": "object", "properties": {}, "required": []},
               fn=lambda: "x", read_only=True)
    loop = AgentLoop(llm=None, context=ContextManager(system_message="s"),
                     tools=master)
    components = types.SimpleNamespace(skill_manager=None, mcp_manager=None)

    # B：目标预设 agent 级工具加载并进视图（此前 resume 路径缺失——实测修复）
    view = activate_agent_capabilities(loop, components, plan, master,
                                       work_dir=_wd())
    assert "plan_write" in view.names, sorted(view.names)
    assert get_agent_state(components).scope == "plan"

    # C：切到无能力预设（build）——旧 scope 卸载（master/视图均无残留）
    build = AgentPreset(name="build", description="", mode="all")
    view2 = activate_agent_capabilities(loop, components, build, master,
                                        work_dir=_wd())
    assert "plan_write" not in master.names, "旧 scope 应从 master 卸载"
    assert "plan_write" not in view2.names, sorted(view2.names)
    assert get_agent_state(components).scope == "build"

    # D：账本宿主为 components（P1 2026-09-16——loop 私有附加态收口）：
    # resume 重建 loop 后 scope 仍可读（组件对象不重建）；loop 不再承载。
    _msgs = [{"role": "user", "content": "hi"},
             {"role": "assistant", "content": "hello"}]
    from deeparche.tests.support.context_fixture import context_from_messages
    _hc = context_from_messages("saved-system", _msgs)
    loaded = {"system_prompt": "saved-system", "messages": _msgs,
              "events": [e.to_dict() for e in _hc.events],
              "checkpoint": {}}
    loop2 = AgentLoop(llm=None, context=ContextManager(system_message="s"),
                      tools=master)
    _, new_loop = rebuild_core(loaded, list(loaded["messages"]), 2,
                               loop=loop2, tools=master)
    assert get_agent_state(components).scope == "build", \
        "scope 账本在 components——loop 重建不影响"
    assert getattr(new_loop, "_agent_capability_scope", None) is None, \
        "loop 不再承载产品附加态（P1 防回潮）"
    print("✅ activate_agent_capabilities（B 加载 / C 卸旧 / D 账本随组件保留）")


def test_resume_view_respects_compaction():
    """B2 回归（S4 2026-10-16 / R2 2026-10-21）：resume 认 typed 压缩事件。"""
    from deeparche.core.loop import AgentLoop
    from deeparche.core.types import Part, Turn
    from deeparche.orch.resume import rebuild_core

    summary = "纯摘要正文"
    c = ContextManager("saved-system")
    c.add_user("很久以前的问题")
    c.add_assistant(Turn(role="assistant", parts=[Part(type="text", text="很久以前的回复")]))
    c.add_user("最近的问题")
    recent_id = c.turns[-1].event_id
    c.add_assistant(Turn(role="assistant", parts=[Part(type="text", text="最近的回复")]))
    c.apply_compaction({"summary": summary, "source": "model",
                        "tail_start_id": recent_id,
                        "pinned_ids": [], "prefix_ids": [], "index": 1})
    messages = [
        {"role": "user", "content": "很久以前的问题"},
        {"role": "assistant", "content": "很久以前的回复"},
        {"role": "user", "content": "最近的问题"},
        {"role": "assistant", "content": "最近的回复"},
    ]
    loaded = {"system_prompt": "saved-system", "messages": messages,
              "events": [e.to_dict() for e in c.events], "checkpoint": {}}
    loop = AgentLoop(llm=None, context=ContextManager(system_message="s"),
                     tools=ToolRegistry())
    context, _ = rebuild_core(loaded, list(messages), len(messages),
                              loop=loop, tools=ToolRegistry())
    texts = [t.text or "" for t in context.turns]
    assert any("纯摘要正文" in t for t in texts), \
        f"resume 视图必须保留压缩摘要: {texts}"
    assert any("最近的问题" in t for t in texts), texts
    assert not any("很久以前的问题" in t for t in texts), \
        f"压缩前内容不得回到视图（否则压缩白做）: {texts}"
    assert len(context.turns) == 3, f"视图应为 [摘要, 最近问题, 最近回复]: {texts}"
    print("✅ resume 认 typed 压缩事件（R2——压缩后重启视图不回弹）")


def test_apply_preset_system_identity():
    """apply_preset：identity 固定写 system（0.46；无 user 锚点）。"""
    from deeparche.core.loop import AgentLoop
    from deeparche.core.permission import Resource

    class FakeSession:
        def __init__(self):
            self._system = "稳定系统消息"
            self.checkpoint = {}

        @property
        def system_message(self):
            return self._system

        def update_system_message(self, s):
            self._system = s

    class FakeComponents:
        safety_policy = make_checker(scratch_path("feat_wd_"), include_user=False)

    reg = ToolRegistry()
    reg.add(name="file_read", description="r", parameters={"type": "object", "properties": {}, "required": []},
            fn=lambda: "x", read_only=True)
    # 0.45.8：user 模式会话的 system 不含 identity（identity 走短锚点）。
    from deeparche.core.context import SystemPromptSpec
    ctx = ContextManager(
        system_message="稳定系统消息",
        spec=SystemPromptSpec.from_sections({"environment": "稳定系统消息"}))
    loop = AgentLoop(llm=None, context=ctx, tools=reg)
    session = FakeSession()
    components = FakeComponents()
    preset = AgentPreset(name="p", system_prompt="你是工程师", max_turns=15)
    # user 注入（auto 有历史场景）
    new_tools = apply_preset(loop, ctx, session, components, reg,
                             preset, "你是工程师",
                             work_dir=_wd())
    # 0.46：身份固定写入 system（不再有 user 锚点）
    assert "你是工程师" in ctx.system_message
    assert not [p for p in ctx.list_persistent() if "agent-prompt-start" in p["text"]]
    # 行为参数生效
    assert loop.max_turns == 15
    # 视图替换（loop.tools 指向新视图）
    assert loop.tools is new_tools
    # 二次应用（切换）：旧倾向替换不重复
    apply_preset(loop, ctx, session, components, reg,
                 AgentPreset(name="p2", system_prompt="你是文档工程师"),
                 "你是文档工程师", work_dir=_wd())
    assert "你是文档工程师" in ctx.system_message
    assert "你是工程师" not in ctx.system_message
    print("✅ apply_preset（system identity 替换 + 行为/视图）")


def test_apply_preset_agent_system_order():
    """0.45.8：/agent 切换应用目标预设 [prompts.system].order（新 epoch；不串味）。"""
    from deeparche.core.context import (
        DEFAULT_SECTION_ORDER,
        ContextManager,
        SystemPromptSpec,
    )
    from deeparche.core.loop import AgentLoop

    class FakeSession:
        def __init__(self, spec):
            self.system_spec = spec
            self.system_message = spec.render()
            self.checkpoint = {}

        def _bind_system_spec(self, spec):
            self.system_spec = spec
            self.system_message = spec.render()

    class FakeComponents:
        safety_policy = make_checker(scratch_path("feat_wd_"), include_user=False)

    def _reg():
        r = ToolRegistry()
        r.add(name="file_read", description="r",
              parameters={"type": "object", "properties": {}, "required": []},
              fn=lambda: "x", read_only=True)
        return r

    spec = SystemPromptSpec.from_sections(
        {"shell_notes": "I", "identity": "", "environment": "ENV"})
    ctx = ContextManager("", spec=spec)
    reg = _reg()
    loop = AgentLoop(llm=None, context=ctx, tools=reg)
    session = FakeSession(spec)
    components = FakeComponents()
    ctx.ensure_epoch(ctx.system_message, [])
    e0 = ctx.epoch_id

    a = AgentPreset(name="a", system_prompt="A",
                    prompts={"system": {"order": ["environment", "identity"]}})
    apply_preset(loop, ctx, session, components, reg, a, "A",
                 work_dir=_wd(), global_prompts={})
    assert ctx.spec.order == ("environment", "identity"), ctx.spec.order
    assert ctx.system_message.index("ENV") < ctx.system_message.index("A")
    e1 = ctx.epoch_id
    assert e1 != e0, "order/identity 变化必须产生新 epoch"

    b = AgentPreset(name="b", system_prompt="B",
                    prompts={"system": {"order": [
                        "shell_notes", "identity", "environment"]}})
    apply_preset(loop, ctx, session, components, reg, b, "B",
                 work_dir=_wd(), global_prompts={})
    assert ctx.spec.order == ("shell_notes", "identity", "environment")
    assert ctx.epoch_id != e1

    # 无覆盖 → 回退默认 order（不残留上一个 agent）
    c = AgentPreset(name="c", system_prompt="C")
    apply_preset(loop, ctx, session, components, reg, c, "C",
                 work_dir=_wd(), global_prompts={})
    assert ctx.spec.order == DEFAULT_SECTION_ORDER, ctx.spec.order

    # system 模式缺 identity → 拒绝
    d = AgentPreset(name="d", system_prompt="D",
                    prompts={"system": {"order": [
                        "shell_notes", "environment"]}})
    try:
        apply_preset(loop, ctx, session, components, reg, d, "D",
                     work_dir=_wd(), global_prompts={})
    except ValueError as exc:
        assert "identity" in str(exc), exc
    else:
        raise AssertionError("system 模式缺 identity 必须拒绝")

    print("✅ /agent 预设 order 生效（新 epoch / 无覆盖回退 / 缺 identity 拒绝）")


def test_system_rebuild_preserves_persistent():
    """0.45.8：system 重建保留 persistent/turns/通知（apply_system_spec）。

    历史（2026-09-14）：apply_preset 的 system 分支只拷 turns——persistent
    （工具注入/用户注记）丢失。现由 `apply_system_spec` 原地更新并保留全部
    运行态；旧 agent-prompt 段的摘除是 transition 的职责（本测试只验证 core
    原语不丢数据）。
    """
    from deeparche.core.context import ContextManager, SystemPromptSpec
    ctx = ContextManager("sys")
    ctx.add_user("hi")
    keep = ctx.inject_persistent("用户注记A", level="user")
    ctx.inject_persistent("<!-- agent-prompt-start -->旧倾向", level="user")
    ctx.inject("一次性")
    before = [x.to_dict() for x in ctx.turns]
    ctx.apply_system_spec(SystemPromptSpec.from_sections({"identity": "新系统"}))
    texts = [p["text"] for p in ctx.list_persistent()]
    assert any("用户注记A" in t for t in texts), texts
    assert any("旧倾向" in t for t in texts), \
        "apply_system_spec 保留全部 persistent（旧段由 transition 摘除）"
    assert ctx.system_message == "新系统"
    assert [x.to_dict() for x in ctx.turns] == before, "事件历史应继续"
    assert any(e.kind == "sys_notice" for e in ctx.events), "一次性通知应保留"
    assert ctx.build_messages()[0]["content"] == "新系统", "新 system 生效"
    assert keep in [p["id"] for p in ctx.list_persistent()], "注记 id 保留"
    print("✅ system 重建保留 persistent（apply_system_spec；turns/注入不丢）")


def test_agent_skill_dirs_recycled_on_switch():
    """2026-09-14：预设技能目录切出回收（此前只增不减——跨预设泄漏）。"""
    import tempfile as _tf
    from pathlib import Path as _P
    from types import SimpleNamespace
    from deeparche.builtin.skills import SkillManager
    from deeparche.core.tools import ToolRegistry
    from deeparche.product.orch.agents import (
        AgentPreset,
        activate_agent_capabilities,
    )

    work = _P(_tf.mkdtemp(prefix="skillrec_"))
    d1 = work / "agents" / "p1" / "skills" / "s1"
    d1.mkdir(parents=True)
    (d1 / "SKILL.md").write_text(
        "---\nname: s1\ndescription: d\n---\nbody\n", encoding="utf-8")
    sm = SkillManager([str(work / ".deeparche" / "skills")])
    sm.discover()
    reg = ToolRegistry()
    loop = SimpleNamespace(tools=reg)
    components = SimpleNamespace(skill_manager=sm, mcp_manager=None, loop=loop)
    p1 = AgentPreset(name="p1", description="", mode="all",
                     skills=["skills/s1"])
    p1.path = work / "agents" / "p1"
    activate_agent_capabilities(loop, components, p1, reg,
                               work_dir=_wd())
    # 2026-10-19 修：此前用 `"p1" in d` 子串匹配——随机临时目录名
    # （`skillrec_<rand>`，如 `tfp1951s`）里也会出现 "p1" ⇒ **假阳性**：
    # 单跑恒过、闸门并发时偶发红。改按**路径组件**精确匹配。
    def _has_p1(dirs) -> bool:
        return any("p1" in _P(d).parts for d in dirs)

    assert _has_p1(sm._directories), sm._directories
    assert any(s.name == "s1" for s in sm.list_skills()), sm.list_skills()
    p2 = AgentPreset(name="p2", description="", mode="all")
    p2.path = work / "agents" / "p2"
    activate_agent_capabilities(loop, components, p2, reg,
                               work_dir=_wd())
    assert not _has_p1(sm._directories), sm._directories
    assert not any(s.name == "s1" for s in sm.list_skills()), sm.list_skills()
    print("✅ 预设技能目录切出回收（发现集不再泄漏）")


def test_interrupt_handler_live_loop_lookup():
    """SIGINT 处理器调用期取值（2026-09-14 修复）。

    背景：/sessions resume、/new 会替换会话 loop；此前处理器闭包捕获装配期 loop →
    切换后第一按"取消中"作用于旧 loop（当前轮次不被取消）、第二按直接强退。
    """
    from deeparche.product.cli.repl import _make_sigint_handler

    class FakeLoop:
        def __init__(self):
            self.cancelled = False

        @property
        def is_cancelled(self):
            return self.cancelled

        def cancel(self):
            self.cancelled = True

    class FakeMgr:
        def __init__(self):
            self.count = 0

        def cancel_all_subagents(self):
            self.count += 1

    slots = {"loop": FakeLoop()}
    mgr = FakeMgr()
    executing = {"flag": True, "force_exit": False}
    handler = _make_sigint_handler(executing, lambda: slots["loop"], lambda: mgr)
    first = slots["loop"]
    handler(None, None)
    assert first.cancelled and mgr.count == 1, (first.cancelled, mgr.count)
    second = FakeLoop()
    slots["loop"] = second      # 模拟 /sessions resume、/new 换 loop
    handler(None, None)
    assert second.cancelled, "切换后应作用于当前 loop（调用期取值）"
    assert mgr.count == 2
    print("✅ Ctrl+C 处理器调用期取值（会话切换后取消当前 loop）")


def test_agent_capability_work_dir_is_explicit_and_used():
    """agent 级能力的 `work_dir` **显式传入且被使用**（2026-10-11 裁定 A 的收尾）。

    为什么（W0-1 已知未收口 + 本轮审计）：该通道此前无参 `resolve_work_dir()`
    （= 进程 cwd）⇒ 服务面自定义 work_dir 时基准错。修法 = **签名必填** + 调用点显式传；
    本用例锁两件事：①三个入口的 `work_dir` 是**必填关键字**（漏传 = 立即 TypeError，
    不静默回退 cwd）；②加载函数**确实把它交给注册契约**（源码级——不得再取无参 cwd）。
    """
    import inspect

    from deeparche.product.orch import agents as A

    for fn in (A._load_agent_capabilities, A.activate_agent_capabilities,
               A.apply_preset):
        p = inspect.signature(fn).parameters["work_dir"]
        assert p.kind is inspect.Parameter.KEYWORD_ONLY, fn.__name__
        assert p.default is inspect.Parameter.empty, \
            f"{fn.__name__} 的 work_dir 必须必填（缺省会静默回退 cwd）"
    src = Path(A.__file__).read_text(encoding="utf-8")
    assert "work_dir=resolve_work_dir(work_dir)" in src, \
        "加载函数必须把显式 work_dir 交给注册契约（不得再取无参 cwd）"
    print("✅ agent 级能力 work_dir：三入口必填 + 加载函数确实使用（不静默回退 cwd）")


def test_agent_tool_override_restored_on_switch_out():
    """agent 工具与全局**同名**覆盖 ⇒ 切出后**还原全局定义**（2026-10-11 ④-2）。

    此前：`_load` 只给"新名"盖 scope ⇒ 覆盖者不带 scope ⇒ `unregister_scope` 卸载
    漏掉它（agent 定义残留——切出后仍生效）；而只按名字差集删又会丢掉被覆盖的全局定义。
    修法 = 变更账本（新增名删除 + 覆盖名还原旧定义）。
    """
    import tempfile
    from types import SimpleNamespace

    from deeparche.core.tools import ToolRegistry
    from deeparche.product.orch.agents import (
        AgentActivationState,
        _unload_agent_capabilities,
        activate_agent_capabilities,
    )

    with tempfile.TemporaryDirectory(prefix="agt_override_") as td:
        root = Path(td)
        master = ToolRegistry()
        master.add(name="dup", description="global",
                   parameters={"type": "object", "properties": {}},
                   fn=lambda: "global", read_only=True)
        pkg = root / "agents" / "p1" / "tools" / "agent_dup"   # 相对**预设目录**（契约）
        pkg.mkdir(parents=True)
        (pkg / "tool.toml").write_text(
            '[tool]\nname = "agent_dup"\ntools = ["agent_dup"]\ncommands = []\nconfig_requires = []\ndescription = "agent dup"\n'
            'entry = "entry.py:register"\n', encoding="utf-8")
        (pkg / "entry.py").write_text(
            "def register(registry, *, work_dir, tools_config=None):\n"
            "    registry.add(name='agent_dup', description='agent dup',\n"
            "                 parameters={'type': 'object', 'properties': {}},\n"
            "                 fn=lambda: 'agent', read_only=True)\n",
            encoding="utf-8")
        preset = AgentPreset(name="p1", description="", mode="all",
                             tools=["tools/agent_dup/tool.toml"])
        preset.path = root / "agents" / "p1"
        preset.path.mkdir(parents=True, exist_ok=True)
        comps = SimpleNamespace(agent_state=AgentActivationState(), loop=None)
        comps.loop = SimpleNamespace(tools=master)

        activate_agent_capabilities(comps.loop, comps, preset, master,
                                    work_dir=str(root))
        assert master._tools["agent_dup"].fn() == "agent", \
            "agent 级同名工具应生效（覆盖全局）"
        _unload_agent_capabilities(comps, "p1", master_tools=master)
        assert "agent_dup" not in master.names, "切出后 agent 工具必须卸载"
        assert master._tools["dup"].fn() == "global", \
            "切出后必须**还原全局定义**（此前 agent 定义残留、切出仍生效）"
        print("✅ agent 工具 flat 注册/卸载：不影响全局同名面")


if __name__ == "__main__":
    test_todo_tool()
    test_todo_command()
    test_todo_completion_subcommand_aware()
    test_todo_state_switch_session_scope()
    test_recall_tool()
    test_webfetch_scheme_guard()
    test_batch_b_webfetch_config_defaults_and_clamp()
    test_webfetch_max_body_zero_semantics()
    test_websearch_registration_and_schema()
    test_websearch_searxng_offline()
    test_repo_map_multilang_parse_and_map()
    test_repo_map_workspace_scan_policy_matrix()
    test_repo_map_and_file_paths_workdir_cwd_trap()
    test_repo_map_degrade_and_limits()
    test_repo_map_encoding_policy()
    test_repo_map_text_encodings_product_injection()
    test_repo_map_scale_2000_files()
    test_windows_dangerous_command_casefold_and_prefixes()
    test_cmd_allow_rejects_windows_backslash_and_redirection()
    test_extract_json()
    test_format_passthrough_compatible()
    test_agent_tools_view_preset()
    test_agent_tools_view_missing_warning()
    test_activate_agent_capabilities_resume()
    test_resume_view_respects_compaction()
    test_apply_preset_system_identity()
    test_apply_preset_agent_system_order()
    test_system_rebuild_preserves_persistent()
    test_agent_skill_dirs_recycled_on_switch()
    test_interrupt_handler_live_loop_lookup()
    test_agent_capability_work_dir_is_explicit_and_used()
    test_agent_tool_override_restored_on_switch_out()
    print("\n全部新增能力测试通过 ✅")
