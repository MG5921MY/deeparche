#!/usr/bin/env python3
"""
MCP 会话生命周期测试套件（2026-08-14 生产就绪——连接超时孤儿进程）。

覆盖：
- 握手超时：挂起服务器（真实子进程）→ start() 抛精确原因（握手超时）→
  **不调用 close()** 子进程也已终止（连接任务内 wait_for 自清理）→ 线程退出
- 正常路径（mock Client）：start → list_tools → call_tool → close 优雅

运行：python tests/test_mcp.py
"""

import os
import subprocess
import sys
import tempfile
import time

code_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, code_dir)
from deeparche.tests._test_bootstrap import setup_stdout  # 导入即钉扎临时根（.tmp/scratch/）


def _pid_alive(pid: int) -> bool:
    """跨平台进程存活检查（Windows tasklist / POSIX kill 0）。

    2026-10-10（T3-P2 批次闸门实测）：**只读字节、自行稳健解码**。
    根因：`tasklist` 在中文 Windows 输出 **GBK**，而 UTF-8 模式
    （`PYTHONUTF8=1` / `PYTHONIOENCODING=utf-8`——门禁子进程就注入后者）下
    `text=True` 会让 `subprocess` 的读取线程抛 `UnicodeDecodeError`，
    `run()` 返回的 `stdout` 变成 **None** ⇒ 本函数 `in r.stdout` 抛
    `TypeError`（**闸门下必红、单跑却绿**——依赖调用方环境的假红）。
    只读字节 + `errors="replace"`：ASCII 段（PID 数字与 `python`）不受影响。
    """
    if sys.platform == "win32":
        from deeparche.core.environment import NO_WINDOW_FLAGS
        r = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                           capture_output=True, creationflags=NO_WINDOW_FLAGS)
        out = (r.stdout or b"").decode("utf-8", errors="replace")
        return str(pid) in out and "python" in out.lower()
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _win_proc_start_time(pid: int) -> float | None:
    try:
        import ctypes
        import ctypes.wintypes as w
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
        k.OpenProcess.restype = w.HANDLE
        k.GetProcessTimes.argtypes = [
            w.HANDLE, ctypes.POINTER(w.FILETIME),
            ctypes.POINTER(w.FILETIME), ctypes.POINTER(w.FILETIME),
            ctypes.POINTER(w.FILETIME),
        ]
        k.GetProcessTimes.restype = w.BOOL
        k.CloseHandle.argtypes = [w.HANDLE]
        h = k.OpenProcess(0x1000, False, int(pid))
        if not h:
            return None
        try:
            a, b, c, d = (w.FILETIME() for _ in range(4))
            if not k.GetProcessTimes(h, ctypes.byref(a), ctypes.byref(b),
                                     ctypes.byref(c), ctypes.byref(d)):
                return None
            return (int(a.dwHighDateTime) << 32 | int(a.dwLowDateTime)) / 1e7
        finally:
            k.CloseHandle(h)
    except Exception:
        return None


def _same_process(pid: int, expected: float | None) -> bool:
    if not _pid_alive(pid):
        return False
    cur = _win_proc_start_time(pid) if sys.platform == "win32" else None
    if cur is None:
        return _pid_alive(pid)
    return expected is None or abs(cur - expected) < 0.02


def test_handshake_timeout_no_orphan():
    """握手超时（挂起服务器）→ 精确错误 + 子进程自终止（无需 close）。

    背景（2026-08-14 生产就绪）：此前 start() 侧超时只抛异常不取消连接
    任务——连接任务悬置到 close() 才清理；若调用方漏 close（异常路径），
    守护线程与 stdio 子进程残留。修复：连接任务内 wait_for(timeout) 强制
    握手期限——任务自行完成 + SDK 取消盾杀进程树。
    """
    from deeparche.builtin.mcp import _MCPSession, MCPServerConfig

    tmp = tempfile.mkdtemp(prefix="test_mcp_")
    pidfile = os.path.join(tmp, "child.pid")
    child_code = (
        "import ctypes,ctypes.wintypes as w,os,time\n"
        "pid=os.getpid(); created=time.time()\n"
        "try:\n"
        "    k=ctypes.WinDLL('kernel32',use_last_error=True)\n"
        "    k.OpenProcess.argtypes=[w.DWORD,w.BOOL,w.DWORD]\n"
        "    k.OpenProcess.restype=w.HANDLE\n"
        "    k.GetProcessTimes.argtypes=[w.HANDLE,ctypes.POINTER(w.FILETIME),\n"
        "        ctypes.POINTER(w.FILETIME),ctypes.POINTER(w.FILETIME),\n"
        "        ctypes.POINTER(w.FILETIME)]\n"
        "    k.GetProcessTimes.restype=w.BOOL\n"
        "    k.CloseHandle.argtypes=[w.HANDLE]\n"
        "    h=k.OpenProcess(0x1000,False,pid)\n"
        "    if h:\n"
        "        a,b,c,d=(w.FILETIME() for _ in range(4))\n"
        "        if k.GetProcessTimes(h,ctypes.byref(a),ctypes.byref(b),\n"
        "                             ctypes.byref(c),ctypes.byref(d)):\n"
        "            created=(int(a.dwHighDateTime)<<32|int(a.dwLowDateTime))/1e7\n"
        "        k.CloseHandle(h)\n"
        "except Exception:\n"
        "    pass\n"
        f"open({pidfile!r},'w').write(f'{{pid}} {{created:.6f}}')\n"
        "time.sleep(600)\n"
    )
    cfg = MCPServerConfig(name="hang",
                          command=[sys.executable, "-c", child_code],
                          timeout=3)

    sess = _MCPSession(cfg)
    t0 = time.time()
    try:
        sess.start()
        assert False, "挂起服务器应触发握手超时"
    except RuntimeError as exc:
        msg = str(exc)
        assert "握手超时" in msg, f"应报精确原因: {msg}"
        # start() 阻塞约 timeout + SDK 清理（2s）——宽限期内的精确报错
        assert time.time() - t0 < 3 + 8, "start 不应因清理无限阻塞"

    # 核心断言：连接任务自完成——即使不调用 close() 子进程也已终止
    assert sess._connect_task is not None and sess._connect_task.done(), \
        "任务内超时后连接任务应完成（无残留 pending）"
    assert os.path.exists(pidfile), "子进程应已启动"
    _parts = open(pidfile, encoding="utf-8").read().split()
    child_pid = int(_parts[0])
    expected = float(_parts[1]) if len(_parts) > 1 else None
    # 等待 SDK 取消盾清理（close stdin→等 2s→杀→reap 2s——有界）
    deadline = time.time() + 10
    while time.time() < deadline and _same_process(child_pid, expected):
        time.sleep(0.2)
    assert not _same_process(child_pid, expected), (
        f"挂起子进程应被终止（无孤儿进程）: pid={child_pid}; "
        f"expected={expected!r}; now={_win_proc_start_time(child_pid)!r}")

    sess.close()
    if sess._thread:
        sess._thread.join(timeout=5)
        assert not sess._thread.is_alive(), "事件循环线程应退出"
    print("✅ MCP 握手超时（精确报错 + 无孤儿进程 + 线程退出）")


def test_normal_connect_and_call():
    """正常路径（mock Client）：start → list_tools → call_tool → close。"""
    import deeparche.builtin.mcp as mcp_mod

    class FakeTool:
        name = "echo"
        description = "回显"
        input_schema = {"type": "object", "properties": {}}

    class FakeToolsResult:
        tools = [FakeTool()]

    class FakeTextPart:
        type = "text"

        def __init__(self, text):
            self.text = text

    class FakeCallResult:
        content = None
        is_error = False

    class FakeClient:
        def __init__(self, transport, mode="auto"):
            self._transport = transport

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def list_tools(self):
            return FakeToolsResult()

        async def call_tool(self, tool_name, arguments):
            FakeCallResult.content = [FakeTextPart(f"ok:{arguments}")]
            return FakeCallResult()

    orig_client, orig_stdio = mcp_mod.Client, mcp_mod.stdio_client
    mcp_mod.Client = FakeClient
    # D02（2026-10-09）：生产代码改为 `stdio_client(params, errlog=…)` 以接住子进程
    # stderr ⇒ 替身须接受该关键字（**只改替身签名，不改任何断言**）。
    mcp_mod.stdio_client = lambda params, **kw: "transport"
    try:
        sess = mcp_mod._MCPSession(mcp_mod.MCPServerConfig(
            name="fake", command=["fake"], timeout=5))
        sess.start()
        tools = sess.list_tools()
        assert tools[0].name == "echo"
        result = sess.call_tool("echo", {"x": 1})
        assert "ok:" in result and "1" in result
        sess.close()
        assert not sess._thread.is_alive()
    finally:
        mcp_mod.Client, mcp_mod.stdio_client = orig_client, orig_stdio
    print("✅ MCP 正常路径（mock：连接/发现/调用/优雅关闭）")


def test_manager_restart():
    """MCPManager.restart（2026-08-18——挂起/异常手动重启——纯客户端
    进程控制）：stop_server（注销工具+关闭会话）+ start_server（重新发现
    + 注册）——不依赖服务器配合；未运行报错。"""
    import deeparche.builtin.mcp as mcp_mod
    from deeparche.core.tools import ToolRegistry

    class FakeTool:
        name = "echo"
        description = "回显"
        input_schema = {"type": "object", "properties": {}}

    class FakeToolsResult:
        tools = [FakeTool()]

    class FakeClient:
        instances = []

        def __init__(self, transport, mode="auto"):
            self._transport = transport
            self.closed = False
            FakeClient.instances.append(self)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def list_tools(self):
            return FakeToolsResult()

        async def call_tool(self, tool_name, arguments):
            return None

        def close(self):
            self.closed = True

    orig_client, orig_stdio = mcp_mod.Client, mcp_mod.stdio_client
    mcp_mod.Client = FakeClient
    # D02（2026-10-09）：生产代码改为 `stdio_client(params, errlog=…)` 以接住子进程
    # stderr ⇒ 替身须接受该关键字（**只改替身签名，不改任何断言**）。
    mcp_mod.stdio_client = lambda params, **kw: "transport"
    try:
        registry = ToolRegistry()
        mgr = mcp_mod.MCPManager(registry)
        cfg = mcp_mod.MCPServerConfig(name="fake", command=["fake"], timeout=5)
        # 启动 + 注册
        tools = mgr.start_server(cfg)
        assert len(tools) == 1
        assert registry.has("mcp__fake__echo")
        first_client = FakeClient.instances[-1]
        # 重启：旧会话关闭（进程终止）+ 工具重注册 + 新会话
        tools2 = mgr.restart("fake")
        assert len(tools2) == 1, "重启应重新发现工具"
        assert registry.has("mcp__fake__echo"), "工具应重新注册"
        assert len(FakeClient.instances) == 2, "应创建新会话"
        assert mgr._clients["fake"] is not first_client, \
            "重启应替换会话实例（旧会话已关闭）"
        assert len(mgr.list_servers()) == 1
        # 未运行 → ValueError
        try:
            mgr.restart("ghost")
            assert False, "未运行服务器应报错"
        except ValueError as exc:
            assert "未运行" in str(exc)
        # 重启失败 → 保持已停止（不残留半态）
        class BoomClient(FakeClient):
            calls = 0

            async def list_tools(self):
                BoomClient.calls += 1
                if BoomClient.calls > 1:
                    raise RuntimeError("服务器挂了")  # 首次启动成功、重启时挂
                return FakeToolsResult()

        mcp_mod.Client = BoomClient
        reg2 = ToolRegistry()
        mgr2 = mcp_mod.MCPManager(reg2)
        mgr2.start_server(cfg)
        try:
            mgr2.restart("fake")
            assert False, "重启失败应抛出"
        except RuntimeError:
            pass
        assert "fake" not in mgr2._clients, "重启失败不残留半态"
        assert not any(n.startswith("mcp__fake__") for n in reg2.names), \
            f"重启失败不得留下 stale 工具: {reg2.names}"
        mcp_mod.Client = FakeClient
        mgr.stop_all()
    finally:
        mcp_mod.Client, mcp_mod.stdio_client = orig_client, orig_stdio
    print("✅ MCPManager.restart（旧会话关闭+重注册+未运行报错+失败无半态）")


def test_call_tool_structured_content():
    """call_tool structuredContent 提取（2026-08-18 P1——2026-07-28 规范）：
    结构化结果优先（JSON 序列化回文本——"不能丢应有信息"）；text 兜底；
    无字段不崩；is_error 保持。"""
    import deeparche.builtin.mcp as mcp_mod
    from deeparche.core.types import StreamEvent

    class FakeTextPart:
        def __init__(self, text):
            self.type = "text"
            self.text = text

    class FakeCallResult:
        content = None
        is_error = False
        structuredContent = None

    class FakeClient:
        def __init__(self, transport, mode="auto"):
            self._transport = transport

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def list_tools(self):
            return type("R", (), {"tools": []})()

        async def call_tool(self, tool_name, arguments):
            return FakeCallResult()

    orig_client, orig_stdio = mcp_mod.Client, mcp_mod.stdio_client
    mcp_mod.Client = FakeClient
    # D02（2026-10-09）：生产代码改为 `stdio_client(params, errlog=…)` 以接住子进程
    # stderr ⇒ 替身须接受该关键字（**只改替身签名，不改任何断言**）。
    mcp_mod.stdio_client = lambda params, **kw: "transport"
    try:
        sess = mcp_mod._MCPSession(mcp_mod.MCPServerConfig(
            name="fake", command=["fake"], timeout=5))
        sess.start()

        # ① structuredContent 优先（结构化结果不丢失）
        FakeCallResult.structuredContent = {"rows": [{"id": 1, "name": "a"}]}
        FakeCallResult.content = [FakeTextPart("文本兜底")]
        FakeCallResult.is_error = False
        r1 = sess.call_tool("echo", {})
        assert '"rows"' in r1 and '"id"' in r1, f"应序列化结构化结果: {r1}"
        assert "文本兜底" not in r1, "结构化优先——text 不混入"

        # ② 无 structuredContent → text 兜底（服务器只回 text——向后兼容）
        FakeCallResult.structuredContent = None
        r2 = sess.call_tool("echo", {})
        assert "文本兜底" in r2

        # ③ 两者皆无 → str(result) 兜底 + 不崩
        FakeCallResult.structuredContent = None
        FakeCallResult.content = None
        r3 = sess.call_tool("echo", {})
        assert r3 != ""

        # ④ is_error 保持（2026-08-26 C2：结构化错误改经 ToolError 哨兵——
        # 文案进异常消息、错误态经 tool_status/error_code 旁路承载）
        FakeCallResult.structuredContent = {"error": "boom"}
        FakeCallResult.is_error = True
        from deeparche.core.errors import ToolError as _TE
        try:
            sess.call_tool("echo", {})
            assert False, "is_error 应抛 ToolError（结构化失败语义）"
        except _TE as exc:
            assert "boom" in str(exc), f"哨兵消息应保留 MCP 文案: {exc}"

        sess.close()
    finally:
        mcp_mod.Client, mcp_mod.stdio_client = orig_client, orig_stdio
    print("✅ call_tool structuredContent（优先/兜底/空安全/is_error）")


def test_build_mcp_server_config_matrix():
    """build_mcp_server_config（2026-09-15——url/command 互斥 + ${ENV} 插值）。

    远程传输配置单源：互斥校验/格式校验/插值/错误不回显值。
    """
    from deeparche.orch.bootstrap import build_mcp_server_config

    # stdio：command 正常
    cfg = build_mcp_server_config({"name": "s", "command": ["npx", "-y", "x"]})
    assert cfg.command == ["npx", "-y", "x"] and cfg.url is None

    # 已删除的 per-tool 权限键不在 owned 字段：未知键 fail-visible
    try:
        build_mcp_server_config({
            "name": "s", "command": ["x"],
            "tool_permissions": {"echo": "confirm"}})
        assert False, "tool_permissions 应作为未知键报错"
    except ValueError as exc:
        assert "未知键" in str(exc) and "tool_permissions" in str(exc), exc

    # stdio：字符串 command 报错（误导性拆分防御）
    try:
        build_mcp_server_config({"name": "s", "command": "npx -y x"})
        assert False, "字符串 command 应报错"
    except ValueError as exc:
        assert "字符串数组" in str(exc)

    # 互斥 / 都缺
    for bad, kw in (({"name": "s", "command": ["a"], "url": "https://x"}, "互斥"),
                    ({"name": "s"}, "url")):
        try:
            build_mcp_server_config(bad)
            assert False, f"应报错: {bad}"
        except ValueError as exc:
            assert kw in str(exc), f"{kw} 应在错误信息中: {exc}"

    # url 格式
    try:
        build_mcp_server_config({"name": "s", "url": "ftp://x"})
        assert False, "非 http(s) url 应报错"
    except ValueError as exc:
        assert "http" in str(exc)

    # url 正常 + headers ${ENV} 插值
    os.environ["MCP_TEST_TOKEN"] = "tok-123"
    try:
        cfg = build_mcp_server_config({
            "name": "s2", "url": "https://mcp.example.com/mcp",
            "headers": {"Authorization": "Bearer ${MCP_TEST_TOKEN}"}})
        assert cfg.url == "https://mcp.example.com/mcp"
        assert cfg.headers == {"Authorization": "Bearer tok-123"}
    finally:
        os.environ.pop("MCP_TEST_TOKEN", None)

    # headers 缺变量 → 显式报错且**不回显值**（只含变量名）
    try:
        build_mcp_server_config({
            "name": "s3", "url": "https://x",
            "headers": {"Authorization": "Bearer ${MCP_MISSING_VAR}"}})
        assert False, "缺失变量应报错"
    except ValueError as exc:
        assert "MCP_MISSING_VAR" in str(exc) and "Bearer" not in str(exc), \
            f"错误信息应含变量名、不含值: {exc}"

    # 非字符串 header 值
    try:
        build_mcp_server_config(
            {"name": "s4", "url": "https://x", "headers": {"A": 1}})
        assert False, "非字符串 header 值应报错"
    except ValueError:
        pass
    print("✅ build_mcp_server_config（互斥/格式/插值/不回显）")


def test_connection_error_classifier():
    """_is_connection_error（2026-09-15——保守分类：只认明确连接态）。

    含因果链遍历与 SDK 合成措辞（HTTP 断链实测：MCPError("Server returned
    an error response") 无因果链可查——按措辞识别）。
    """
    from deeparche.builtin.mcp import MCPManager
    from deeparche.core.errors import ToolError
    try:
        from mcp.shared.exceptions import MCPError
    except ImportError:  # pragma: no cover
        MCPError = None

    assert MCPManager._is_connection_error(ConnectionResetError("reset"))
    assert MCPManager._is_connection_error(BrokenPipeError("broken pipe"))
    assert MCPManager._is_connection_error(RuntimeError("Connection closed"))
    assert MCPManager._is_connection_error(RuntimeError("server process exited"))
    if MCPError is not None:
        assert MCPManager._is_connection_error(
            MCPError(-32603, "Server returned an error response")), \
            "HTTP 断链措辞"
        assert MCPManager._is_connection_error(
            MCPError(-32600, "Session terminated")), "会话终止措辞"
    try:
        import anyio
        assert MCPManager._is_connection_error(anyio.ClosedResourceError())
    except ImportError:
        pass
    # 因果链：包装异常（__cause__ 为连接类）→ 触发
    wrapped = RuntimeError("调用失败")
    wrapped.__cause__ = ConnectionResetError("reset")
    assert MCPManager._is_connection_error(wrapped), "因果链应可达"
    # 因果链中有 ToolError → 否决（业务错误优先）
    wrapped2 = RuntimeError("调用失败")
    wrapped2.__cause__ = ToolError("业务失败")
    assert not MCPManager._is_connection_error(wrapped2), "业务错误否决"
    # 不触发：业务错误 / 调用超时 / 手动语义
    assert not MCPManager._is_connection_error(ToolError("业务失败"))
    assert not MCPManager._is_connection_error(
        RuntimeError("MCP server 'x' 工具调用超时（300s）"))
    assert not MCPManager._is_connection_error(
        RuntimeError("MCP server 'x' 未连接"))
    assert not MCPManager._is_connection_error(RuntimeError("服务器已停止"))
    print("✅ 连接态分类（明确触发/因果链；业务/超时/未连接不触发）")


def test_topology_rebuild_and_reconnect():
    """D0 拓扑回填（start/stop/restart → 回调）+ 自动重连（2026-09-15）。

    重连：连接态异常 → 后台退避 → stop+start 原语 → 视图回填；
    手动 stop 作废进行中的重连（不复活已停止服务器）。
    """
    import types as _types
    import deeparche.builtin.mcp as mcp_mod
    from deeparche.core.tools import ToolRegistry

    class FakeTool:
        name = "echo"
        description = "回显"
        input_schema = {"type": "object", "properties": {}}

    class FakeToolsResult:
        tools = [FakeTool()]

    class FakeClient:
        instances: list = []
        fail_calls = 0  # >0 时 call_tool 抛连接态异常（每次调用减一）

        def __init__(self, transport, mode="auto"):
            FakeClient.instances.append(self)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def list_tools(self):
            return FakeToolsResult()

        async def call_tool(self, tool_name, arguments):
            if FakeClient.fail_calls > 0:
                FakeClient.fail_calls -= 1
                raise RuntimeError("Connection closed")
            return _types.SimpleNamespace(
                content=[_types.SimpleNamespace(type="text", text="ok")],
                structuredContent=None, is_error=False)

    orig_client, orig_stdio = mcp_mod.Client, mcp_mod.stdio_client
    mcp_mod.Client = FakeClient
    # D02（2026-10-09）：生产代码改为 `stdio_client(params, errlog=…)` 以接住子进程
    # stderr ⇒ 替身须接受该关键字（**只改替身签名，不改任何断言**）。
    mcp_mod.stdio_client = lambda params, **kw: "transport"
    try:
        registry = ToolRegistry()
        mgr = mcp_mod.MCPManager(registry, reconnect_backoff_max=1.0)
        events = []
        mgr.set_on_tools_changed(lambda: events.append("view"))
        cfg = mcp_mod.MCPServerConfig(name="fake", command=["fake"], timeout=5)

        # D0：start 触发回填
        mgr.start_server(cfg)
        assert events, "start_server 应触发视图回填"
        assert registry.execute("mcp__fake__echo", {}) == "ok"

        # 连接态异常 → 触发重连（本调用照常报错）
        n_clients = len(FakeClient.instances)
        FakeClient.fail_calls = 1
        try:
            registry.execute("mcp__fake__echo", {})
            assert False, "连接态异常应上抛"
        except RuntimeError:
            pass
        assert mgr.reconnect_status("fake") is not None or \
            len(FakeClient.instances) > n_clients, "应调度重连"

        # 等待重连成功（退避 1s + 余量）
        deadline = time.time() + 8
        while time.time() < deadline and mgr.reconnect_status("fake") is not None:
            time.sleep(0.2)
        assert mgr.reconnect_status("fake") is None, "重连应成功并清状态"
        assert len(FakeClient.instances) > n_clients, "重连应创建新会话"
        assert registry.execute("mcp__fake__echo", {}) == "ok", "重连后工具可用"
        assert mgr._owners.get("fake") == "global", \
            "重连复用 stop/start 后必须恢复 owner 归属账本"
        assert events.count("view") >= 2, "重连成功应再次回填"

        # 手动 stop 作废进行中的重连（不复活）
        FakeClient.fail_calls = 1
        try:
            registry.execute("mcp__fake__echo", {})
            assert False
        except RuntimeError:
            pass
        assert mgr.reconnect_status("fake") is not None, "应已调度重连"
        mgr.stop_server("fake")
        n_after_stop = len(FakeClient.instances)
        time.sleep(1.6)  # 超过首次退避
        assert len(FakeClient.instances) == n_after_stop, \
            "手动 stop 后旧重连不得复活"
        assert not registry.has("mcp__fake__echo"), "stop 后工具应注销"

        # D0：stop 也触发回填（工具消失可见）
        assert events.count("view") >= 3, "stop_server 应触发视图回填"
        mgr.stop_all()
        assert mgr._closing, "stop_all 应进入关闭态（免回填/停重连）"
    finally:
        mcp_mod.Client, mcp_mod.stdio_client = orig_client, orig_stdio
    print("✅ 拓扑回填 + 自动重连（触发/退避/回填/手动作废）")


def test_stderr_head_tail():
    """D02 增强（2026-10-10）：失败诊断取**首尾**——npm 类工具的真因在首行。

    实测（T32-#3）：`npx` 的根因是首部的 `npm error code EPERM` + `npm error path
    …_cacache/tmp/…`；末部只有误导性建议（"Log files were not written… / try running
    … as root"）。此前只取"尾部 6 行" ⇒ 根因被整段截掉。
    """
    from deeparche.builtin.mcp import _StderrTail

    buf = _StderrTail()
    for ln in ("a", "b", "c"):
        buf.write(ln + "\n")
    assert buf.head_tail() == "a | b | c", buf.head_tail()

    buf2 = _StderrTail()
    head = ["npm error code EPERM", "npm error syscall open",
            "npm error path C:/x/_cacache/tmp/y", "npm error errno EPERM"]
    middle = [f"npm error     at async step{i}" for i in range(20)]
    tail = ["npm error If you believe this might be a permissions issue",
            "npm error Log files were not written due to an error writing",
            "npm error You can rerun the command with `--loglevel=verbose`"]
    for ln in head + middle + tail:
        buf2.write(ln + "\n")
    out = buf2.head_tail()
    assert out.startswith("npm error code EPERM"), out[:140]
    assert "npm error path C:/x/_cacache/tmp/y" in out, out[:200]
    assert "…" in out, out
    assert tail[-1] in out, out
    assert "step10" not in out, "中间段应省略"

    buf3 = _StderrTail()
    buf3.write("x\n")
    buf3.close()
    assert buf3.head_tail() == "", "关闭后取诊断必须安全返回空串（绝不抛）"
    print("✅ D02 stderr 首尾诊断（真因首行保住 / 中间省略 / 关闭后不抛）")


def test_stop_all_survives_keyboard_interrupt():
    """MCP 关闭路径对 Ctrl+C 免疫（2026-10-13 用户实测缺陷——退出打印 traceback）。

    缺陷链（用户截图逐帧）：CLI 退出（Ctrl+C 双击 / EOF / `/quit`）→ `stop_all()`
    → 每个 server `session.close()` → `asyncio.run_coroutine_threadsafe(...).result()`
    停在 `threading.Condition.wait()`；用户此时**再按** Ctrl+C ⇒ `KeyboardInterrupt`
    在那里抛出——它继承 `BaseException`、**不是** `Exception` ⇒ 旧代码
    `except Exception` 放它冒泡 ⇒ 退出时整段 traceback（且 `_stop_internal` 的
    注销逻辑被跳过 ⇒ server 半态残留）。

    修法（三层兜底，全部 `BaseException`）：`close()` 的两处等待 ·
    `_stop_internal` 的 `session.close()` · `stop_all()` 的逐 server 循环。
    清理是**尽力而为**语义（落盘/停子进程都要做，中断只影响"是否继续等"）。
    本断言零成本（无真实子进程）：假 session 的 `close()` 抛 KeyboardInterrupt
    ⇒ `stop_all()` 不冒泡 **且** 注销仍完成（不留半态）。
    """
    from deeparche.builtin import mcp as mcp_mod
    from deeparche.core.tools import ToolRegistry

    class _InterruptingSession:
        def close(self) -> None:
            raise KeyboardInterrupt

    mgr = mcp_mod.MCPManager(ToolRegistry())
    mgr._clients["probe"] = _InterruptingSession()
    mgr._servers["probe"] = object()
    mgr._tools["probe"] = {}
    mgr.stop_all()                     # 不得冒泡 KeyboardInterrupt
    assert "probe" not in mgr._clients, "被中断的 server 仍应完成注销（尽力清理）"
    assert "probe" not in mgr._servers, "server 记录应清理（不留半态）"
    print("✅ MCP 关闭路径对 Ctrl+C 免疫（close/_stop_internal/stop_all 三层兜底）")


def test_start_all_parallel_and_ordered():
    """`MCPManager.start_all` —— 批量启动**单源**：并行 + 顺序确定 + 单点失败不阻断。

    2026-10-13 P1（启动优化）：批量启动此前在**三处各自串行 for 循环**（同一能力
    三处实现——违反"路径单一"；且串行：实测两个 server 9.67s → 并行 5.81s）。
    本断言用**假 start_server**（零成本、零子进程）钉住三条契约：
    ① 并行（两个慢启动重叠 ⇒ 总耗时远小于串行之和）；
    ② 结果**顺序与 servers 一致**（调用方按序展示/告警）；
    ③ 单点失败**不阻断**其余，且失败项带原因（与既有逐处语义一致）。
    """
    from deeparche.builtin import mcp as mcp_mod
    from deeparche.core.tools import ToolRegistry

    mgr = mcp_mod.MCPManager(ToolRegistry())
    seen: list[str] = []

    def _fake_start(cfg):
        seen.append(cfg.name)
        time.sleep(0.25)                      # 模拟每个 server 的启动耗时
        if cfg.name == "bad":
            raise RuntimeError("探针失败")
        return []

    mgr.start_server = _fake_start           # 实例属性覆盖（不碰真实子进程）
    servers = [{"name": "a"}, {"name": "bad"}, {"name": "c"}]
    t0 = time.perf_counter()
    results = mgr.start_all(
        servers,
        build=lambda s: mcp_mod.MCPServerConfig(name=s["name"], command=["x"]))
    dt = time.perf_counter() - t0

    assert [r[0] for r in results] == ["a", "bad", "c"], f"顺序应与配置一致：{results}"
    assert [r[1] for r in results] == [True, False, True], results
    assert "探针失败" in results[1][2], results
    assert sorted(seen) == ["a", "bad", "c"], seen
    assert dt < 0.6, f"并行未生效（三个各 0.25s ⇒ 应 ≈0.25–0.4s，实测 {dt:.2f}s）"
    print("✅ MCP start_all（并行 + 顺序确定 + 单点失败不阻断）")


def test_sync_configs_diff_and_scope():
    """`MCPManager.sync_configs` —— 配置**差量同步** + **scope 隔离**（2026-10-13）。

    用户报障：热重载 refresh 此前只对**已存在**的 server 调 `restart(name)` ⇒
    **新增的 MCP 永不生效**（抛"未运行"被 `except: pass` 静默吞掉）、删除的残留。
    差量同步把"配置 ↔ 运行态"对齐：新增 ⇒ start · 移除 ⇒ stop · 变更 ⇒ restart。
    **scope 隔离**（owner 账本）：全局同步不得误停智能体级（`agent:<name>`）连接。
    零成本（假 start/stop/restart——不启子进程）。
    """
    from deeparche.builtin import mcp as mcp_mod
    from deeparche.core.tools import ToolRegistry

    mgr = mcp_mod.MCPManager(ToolRegistry())
    started: list[str] = []
    stopped: list[str] = []
    restarted: list[str] = []

    def _fake_start(cfg, *, scope="global"):
        started.append(f"{cfg.name}@{scope}")
        mgr._servers[cfg.name] = cfg
        mgr._clients[cfg.name] = object()
        mgr._owners[cfg.name] = scope
        return []

    def _fake_stop(name):
        stopped.append(name)
        mgr._servers.pop(name, None)
        mgr._clients.pop(name, None)
        mgr._owners.pop(name, None)
        return 0

    def _fake_restart(name, *, config=None):
        restarted.append(name)
        assert config is not None, "sync_configs 变更须注入新配置（归一后）"
        return []

    mgr.start_server = _fake_start
    mgr.stop_server = _fake_stop
    mgr.restart = _fake_restart

    def _build(s):
        return mcp_mod.MCPServerConfig(name=s["name"],
                                       command=list(s.get("command") or ["x"]))

    # ① 新增即生效（本次修复的核心）
    r = mgr.sync_configs([{"name": "a"}, {"name": "b"}], build=_build)
    assert sorted(started) == ["a@global", "b@global"], started
    assert all(ok for _, ok, _ in r), r
    # ② 移除断开 + 新增（a 移除 / b 保留 / c 新增）
    started.clear()
    mgr.sync_configs([{"name": "b"}, {"name": "c"}], build=_build)
    assert stopped == ["a"], stopped
    assert started == ["c@global"], started
    # ③ 配置变更 ⇒ 重启
    mgr.sync_configs([{"name": "b", "command": ["y"]}, {"name": "c"}],
                     build=_build)
    assert restarted == ["b"], restarted
    # ④ scope 隔离：智能体级连接不被全局同步误停
    mgr._owners["agent-x"] = "agent:probe"
    mgr._servers["agent-x"] = _build({"name": "agent-x"})
    mgr._clients["agent-x"] = object()
    stopped.clear()
    mgr.sync_configs([{"name": "b"}, {"name": "c"}], build=_build)
    assert "agent-x" not in stopped, f"全局同步误停智能体级连接：{stopped}"
    print("✅ MCP sync_configs（新增即生效 / 移除断开 / 变更重启 / scope 隔离）")


def test_aggregate_configs_global_and_active_agent():
    """P2a：`aggregate_configs` 聚合 global + active agent，清理失活 agent scope。"""
    from deeparche.builtin import mcp as mcp_mod
    from deeparche.core.tools import ToolRegistry

    mgr = mcp_mod.MCPManager(ToolRegistry())
    started: list[str] = []
    stopped: list[str] = []

    def _fake_start(cfg, *, scope="global"):
        started.append(f"{cfg.name}@{scope}")
        mgr._servers[cfg.name] = cfg
        mgr._clients[cfg.name] = object()
        mgr._owners[cfg.name] = scope
        return []

    def _fake_stop(name):
        stopped.append(name)
        mgr._servers.pop(name, None)
        mgr._clients.pop(name, None)
        mgr._owners.pop(name, None)
        return 0

    def _fake_restart(name, *, config=None):
        return []

    mgr.start_server = _fake_start
    mgr.stop_server = _fake_stop
    mgr.restart = _fake_restart

    def _build(s):
        return mcp_mod.MCPServerConfig(name=s["name"],
                                       command=list(s.get("command") or ["x"]))

    # 首次：global + agent:alpha 一起物化
    mgr.aggregate_configs(
        [{"name": "g1"}], [{"name": "a1"}],
        agent_scope="agent:alpha", build=_build)
    assert started == ["g1@global", "a1@agent:alpha"], started
    assert mgr._owners == {"g1": "global", "a1": "agent:alpha"}, mgr._owners

    # 切到 agent:beta：alpha 移除、global 不重建（sync_global=False）
    started.clear()
    stopped.clear()
    mgr.aggregate_configs(
        [{"name": "g1"}], [{"name": "b1"}],
        agent_scope="agent:beta", build=_build, sync_global=False)
    assert "g1" not in stopped, f"global 不得被 agent 聚合误停：{stopped}"
    assert stopped == ["a1"], stopped
    assert started == ["b1@agent:beta"], started
    assert mgr._owners == {"g1": "global", "b1": "agent:beta"}, mgr._owners
    print("✅ MCP aggregate_configs（global + active agent；失活 agent scope 清理）")


def test_default_cwd_normalization():
    """PROP-000086：stdio 子进程 cwd 归一（None/相对/绝对）。

    验收：未配置 cwd → work_dir；相对 cwd → work_dir/相对；绝对 cwd 保持；
    restart 沿已归一的配置重连（不退回原始相对值）；无 default_cwd 的直接
    库用法保持旧行为（cwd 原样）。
    """
    import types as _types

    import deeparche.builtin.mcp as mcp_mod
    from deeparche.core.tools import ToolRegistry

    captured: list[str | None] = []

    class FakeClient:
        def __init__(self, transport, mode="auto"):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def list_tools(self):
            return _types.SimpleNamespace(tools=[])

    def _fake_stdio(params, **kw):
        captured.append(params.cwd)
        return "transport"

    tmp = tempfile.mkdtemp(prefix="mcp_cwd_")
    abs_dir = tempfile.mkdtemp(prefix="mcp_cwd_abs_")
    orig_client, orig_stdio = mcp_mod.Client, mcp_mod.stdio_client
    mcp_mod.Client = FakeClient
    mcp_mod.stdio_client = _fake_stdio
    try:
        mgr = mcp_mod.MCPManager(ToolRegistry(), default_cwd=tmp)

        # ① cwd=None → default_cwd（work_dir）
        mgr.start_server(mcp_mod.MCPServerConfig(
            name="none", command=["fake"], timeout=5))
        assert captured[-1] == tmp, f"None 应落到 work_dir: {captured[-1]!r}"

        # ② 相对 cwd → work_dir 下的相对路径
        mgr.start_server(mcp_mod.MCPServerConfig(
            name="rel", command=["fake"], cwd="sub", timeout=5))
        assert captured[-1] == os.path.join(tmp, "sub"), captured[-1]

        # ③ 绝对 cwd → 保持
        mgr.start_server(mcp_mod.MCPServerConfig(
            name="abs", command=["fake"], cwd=abs_dir, timeout=5))
        assert captured[-1] == abs_dir, captured[-1]

        # ④ restart 沿归一后的配置（相对值不得按进程 cwd 重新解释）
        mgr.restart("rel")
        assert captured[-1] == os.path.join(tmp, "sub"), captured[-1]

        # ⑤ 无 default_cwd（直接库用法）→ cwd 语义保持旧行为
        legacy = mcp_mod.MCPManager(ToolRegistry())
        legacy.start_server(mcp_mod.MCPServerConfig(
            name="raw", command=["fake"], timeout=5))
        assert captured[-1] is None, "无 default_cwd 时 None 应保持 None"
        legacy.start_server(mcp_mod.MCPServerConfig(
            name="raw-rel", command=["fake"], cwd="sub", timeout=5))
        assert captured[-1] == "sub", "无 default_cwd 时相对 cwd 原样"
        legacy.stop_all()
        mgr.stop_all()
    finally:
        mcp_mod.Client, mcp_mod.stdio_client = orig_client, orig_stdio
    print("✅ MCP default_cwd（None→work_dir / 相对→work_dir/rel / 绝对保持 / "
          "restart 同源 / 无默认保持旧行为）")


def test_default_cwd_start_all_and_sync_configs():
    """PROP-000086：start_all / sync_configs 与 start_server 同源归一 cwd。

    - start_all：批量启动的 None/相对 cwd 均落到 work_dir；
    - sync_configs：新增/变更走归一配置；配置未变时**不得**因归一差
      触发无意义重启（比较基准一致）。
    """
    import types as _types

    import deeparche.builtin.mcp as mcp_mod
    from deeparche.core.tools import ToolRegistry
    from deeparche.orch.bootstrap import build_mcp_server_config

    captured: list[str | None] = []

    class FakeClient:
        instances: list = []

        def __init__(self, transport, mode="auto"):
            FakeClient.instances.append(self)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def list_tools(self):
            return _types.SimpleNamespace(tools=[])

    def _fake_stdio(params, **kw):
        captured.append(params.cwd)
        return "transport"

    tmp = tempfile.mkdtemp(prefix="mcp_cwd_life_")
    orig_client, orig_stdio = mcp_mod.Client, mcp_mod.stdio_client
    mcp_mod.Client = FakeClient
    mcp_mod.stdio_client = _fake_stdio
    try:
        # ① start_all：None + relative 均按 work_dir 归一
        mgr = mcp_mod.MCPManager(ToolRegistry(), default_cwd=tmp)
        results = mgr.start_all(
            [{"name": "a", "command": ["fake"]},
             {"name": "b", "command": ["fake"], "cwd": "sub"}],
            build=build_mcp_server_config)
        assert all(ok for _, ok, _ in results), results
        assert set(captured) == {tmp, os.path.join(tmp, "sub")}, captured
        mgr.stop_all()

        # ② sync_configs 新增：None cwd → work_dir
        captured.clear()
        mgr2 = mcp_mod.MCPManager(ToolRegistry(), default_cwd=tmp)
        r = mgr2.sync_configs(
            [{"name": "s", "command": ["fake"]}],
            build=build_mcp_server_config)
        assert all(ok for _, ok, _ in r), r
        assert captured == [tmp], captured

        # ③ 配置未变：归一比较一致 → 不重启（会话实例不增加）
        n_clients = len(FakeClient.instances)
        r = mgr2.sync_configs(
            [{"name": "s", "command": ["fake"]}],
            build=build_mcp_server_config)
        assert all(ok for _, ok, _ in r), r
        assert len(FakeClient.instances) == n_clients, \
            "归一后配置相等时不应重启"

        # ④ 变更（relative cwd）：归一后与运行态不同 → 重启并使用 work_dir/rel
        r = mgr2.sync_configs(
            [{"name": "s", "command": ["fake"], "cwd": "sub"}],
            build=build_mcp_server_config)
        assert all(ok for _, ok, _ in r), r
        assert len(FakeClient.instances) == n_clients + 1, "变更应重启"
        assert captured[-1] == os.path.join(tmp, "sub"), captured[-1]
        mgr2.stop_all()
    finally:
        mcp_mod.Client, mcp_mod.stdio_client = orig_client, orig_stdio
    print("✅ MCP start_all/sync_configs（None/相对归一 / 未变不重启 / 变更生效）")


def test_make_mcp_manager_default_cwd_and_dump_dir():
    """PROP-000086：make_mcp_manager 传 work_dir 作为默认 cwd（子代理同源）。

    子代理/预设 MCP 管理器均经注入的 `mcp_manager_factory`（即本工厂）
    创建 ⇒ 此处钉住工厂契约：default_cwd=work_dir；output_dump_dir 仍按
    `resolve_dump_dir(tools_cfg, work_dir)` 解析（不回归）。
    """
    import types as _types

    import deeparche.builtin.mcp as mcp_mod
    from deeparche.core.tools import ToolRegistry
    from deeparche.product.orch.app import make_mcp_manager
    from deeparche.product.tools.registry import resolve_dump_dir

    captured: list[str | None] = []

    class FakeClient:
        def __init__(self, transport, mode="auto"):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def list_tools(self):
            return _types.SimpleNamespace(tools=[])

    def _fake_stdio(params, **kw):
        captured.append(params.cwd)
        return "transport"

    tmp = tempfile.mkdtemp(prefix="mcp_cwd_factory_")
    orig_client, orig_stdio = mcp_mod.Client, mcp_mod.stdio_client
    mcp_mod.Client = FakeClient
    mcp_mod.stdio_client = _fake_stdio
    try:
        mgr = make_mcp_manager(ToolRegistry(), {}, tmp)
        assert mgr._default_cwd == tmp, "工厂应把 work_dir 注入 default_cwd"
        assert mgr._dump_dir == resolve_dump_dir({}, tmp), \
            "output_dump_dir 解析不回归"
        mgr.start_server(mcp_mod.MCPServerConfig(
            name="child", command=["fake"], timeout=5))
        assert captured[-1] == tmp, f"stdio 子进程 cwd 应为 work_dir: {captured[-1]!r}"
        mgr.stop_all()

        # 显式 output_dump_dir（相对）仍按 work_dir 解析
        mgr2 = make_mcp_manager(
            ToolRegistry(), {"output_dump_dir": "dumps"}, tmp)
        assert mgr2._dump_dir == os.path.join(tmp, "dumps"), mgr2._dump_dir
    finally:
        mcp_mod.Client, mcp_mod.stdio_client = orig_client, orig_stdio
    print("✅ make_mcp_manager（work_dir→default_cwd 同源 / output_dump_dir 不回归）")


def test_rebind_registry_replaces_scope_and_keeps_lazy():
    """rebind：目标旧 mcp scope 先清后注册；lazy 工具不被提前物化；无告警。"""
    import contextlib
    import io
    from types import SimpleNamespace

    import deeparche.builtin.mcp as mcp_mod
    from deeparche.builtin.mcp import MCPToolInfo
    from deeparche.core.tools import ToolRegistry

    class _Session:
        config = SimpleNamespace(name="srv")

    target = ToolRegistry()
    target.add(name="other", description="保留", fn=lambda: "keep")
    target.add(name="mcp__srv__old", description="旧", fn=lambda: "old",
               scope="mcp__srv")
    target.add(name="mcp__gone__old", description="失活", fn=lambda: "old",
               scope="mcp__gone")
    mgr = mcp_mod.MCPManager(target)
    mgr._clients["srv"] = _Session()
    mgr._tools["srv"] = [
        MCPToolInfo("t1", "已激活", {}, "srv"),
        MCPToolInfo("lazy1", "待检索", {}, "srv"),
    ]
    mgr._lazy["srv"] = {"lazy1": mgr._tools["srv"][1]}

    stderr = io.StringIO()
    with contextlib.redirect_stderr(stderr):
        mgr.rebind_registry(target, clear_scopes=["gone"])
    assert target.get("mcp__srv__old") is None, "旧 scope 工具必须被替换"
    assert target.get("mcp__srv__t1") is not None, "已发现工具必须重新注册"
    assert target.get("mcp__srv__lazy1") is None, "lazy 工具不得被 rebind 提前物化"
    assert target.get("mcp__gone__old") is None, "clear_scopes 必须清失活 server"
    assert target.get("other") is not None, "不得触碰其他 scope"
    assert "重复注册" not in stderr.getvalue(), stderr.getvalue()

    # 无变化刷新（再次 rebind）：同名工具已存在也必须先清后注册，不得告警。
    stderr2 = io.StringIO()
    with contextlib.redirect_stderr(stderr2):
        mgr.rebind_registry(target)
    names = [n for n in target.names if n.startswith("mcp__srv__")]
    assert names == ["mcp__srv__t1"], names
    assert "重复注册" not in stderr2.getvalue(), stderr2.getvalue()
    print("✅ rebind_registry（目标 mcp scope 整组替换 / clear_scopes / lazy 保持 / 无告警）")


def test_aggregate_configs_dedupes_global_agent_same_name():
    """global 与 agent 同名 server：按 agent 覆盖 global，不启动两份，警告可见。"""
    import warnings

    import deeparche.builtin.mcp as mcp_mod
    from deeparche.core.tools import ToolRegistry

    mgr = mcp_mod.MCPManager(ToolRegistry())
    calls: list[tuple[str, list[str]]] = []

    def _fake_sync(servers, *, build, scope, parallel=True):
        calls.append((scope, [str(s.get("name")) for s in servers or ()]))
        return []

    mgr.sync_configs = _fake_sync
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        results = mgr.aggregate_configs(
            [{"name": "same"}, {"name": "g1"}],
            [{"name": "same"}, {"name": "a1"}],
            agent_scope="agent:probe", build=lambda s: s)
    assert results == [], results
    assert calls == [("global", ["g1"]),
                     ("agent:probe", ["same", "a1"])], calls
    assert any("agent 覆盖 global" in str(w.message) and "same" in str(w.message)
               for w in caught), [str(w.message) for w in caught]
    print("✅ aggregate_configs 同名去重（agent 覆盖 global / global 让位 / warning 可见）")


def _install_fake_mcp_transport(mgr, *, started, stopped, restarted,
                                events=None):
    """给真实 MCPManager 注入不触网的 start/stop/restart 记录器。

    fake start 保留真实 `_start_internal` 的 "already running" 守卫——否则
    同名接管测试会在假启动里被静默掩盖（start 直接覆盖 `_clients`）。
    `events` 可选，按发生顺序记录 ("start"/"stop", ...)，用于钉住
    "旧 owner 先停、当前 agent 后启"。
    """
    import deeparche.builtin.mcp as mcp_mod

    def _fake_start(cfg, *, scope="global"):
        if cfg.name in mgr._clients:
            raise ValueError(f"MCP server '{cfg.name}' already running")
        started.append((cfg.name, str((cfg.command or [""])[0]), scope))
        if events is not None:
            events.append(("start", cfg.name,
                           str((cfg.command or [""])[0]), scope))
        mgr._servers[cfg.name] = cfg
        mgr._clients[cfg.name] = object()
        mgr._tools[cfg.name] = []
        mgr._owners[cfg.name] = scope
        mgr._registry.replace_scope(
            f"mcp__{cfg.name}",
            lambda target: target.add(
                name=f"mcp__{cfg.name}__probe",
                description=str((cfg.command or [""])[0]),
                parameters={"type": "object", "properties": {}},
                fn=lambda: "ok", scope=f"mcp__{cfg.name}"))
        return []

    def _fake_stop(name):
        stopped.append(name)
        if events is not None:
            events.append(("stop", name))
        mgr._servers.pop(name, None)
        mgr._clients.pop(name, None)
        mgr._tools.pop(name, None)
        mgr._owners.pop(name, None)
        mgr._registry.unregister_scope(f"mcp__{name}")
        return 0

    def _fake_restart(name, *, config=None):
        restarted.append(name)
        if config is not None:
            mgr._servers[name] = config
        return []

    mgr.start_server = _fake_start
    mgr.stop_server = _fake_stop
    mgr.restart = _fake_restart

    def _build(srv):
        return mcp_mod.MCPServerConfig(
            name=srv["name"], command=list(srv.get("command") or ["x"]))

    return _build


def test_aggregate_configs_agent_overrides_global_same_name():
    """真实 aggregate/sync 路径：同名 server 只启动 agent 配置并整组注册。"""
    import warnings

    import deeparche.builtin.mcp as mcp_mod
    from deeparche.core.tools import ToolRegistry

    reg = ToolRegistry()
    mgr = mcp_mod.MCPManager(reg)
    started: list[tuple[str, str, str]] = []
    stopped: list[str] = []
    restarted: list[str] = []
    build = _install_fake_mcp_transport(
        mgr, started=started, stopped=stopped, restarted=restarted)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        results = mgr.aggregate_configs(
            [{"name": "same", "command": ["v1"]},
             {"name": "g1", "command": ["g"]}],
            [{"name": "same", "command": ["v2"]}],
            agent_scope="agent:probe", build=build)
    assert all(ok for _name, ok, _err in results), results
    assert started == [("g1", "g", "global"),
                       ("same", "v2", "agent:probe")], started
    assert stopped == [], stopped
    assert mgr._owners == {"g1": "global",
                           "same": "agent:probe"}, mgr._owners
    same_tools = [n for n in reg.names if n.startswith("mcp__same__")]
    assert same_tools == ["mcp__same__probe"], same_tools
    assert reg.get("mcp__same__probe").description == "v2", \
        "同名工具必须来自 agent 配置（v2），不得是 global（v1）"
    assert any("agent 覆盖 global" in str(w.message) and "same" in str(w.message)
               for w in caught), [str(w.message) for w in caught]
    print("✅ 真实 aggregate：global+agent 同名 -> 只启动/注册 agent 配置")


def test_aggregate_configs_cleans_stale_global_owner_without_global_sync():
    """sync_global=False 时也必须断开旧 global owner，agent 才能接管同名。"""
    import warnings

    import deeparche.builtin.mcp as mcp_mod
    from deeparche.core.tools import ToolRegistry

    reg = ToolRegistry()
    mgr = mcp_mod.MCPManager(reg)
    started: list[tuple[str, str, str]] = []
    stopped: list[str] = []
    restarted: list[str] = []
    build = _install_fake_mcp_transport(
        mgr, started=started, stopped=stopped, restarted=restarted)

    mgr.aggregate_configs(
        [{"name": "same", "command": ["v1"]}], [],
        agent_scope="agent:probe", build=build)
    assert mgr._owners == {"same": "global"}, mgr._owners
    started.clear()

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        results = mgr.aggregate_configs(
            [{"name": "same", "command": ["v1"]}],
            [{"name": "same", "command": ["v2"]}],
            agent_scope="agent:probe", build=build, sync_global=False)
    assert all(ok for _name, ok, _err in results), results
    assert stopped == ["same"], stopped
    assert started == [("same", "v2", "agent:probe")], started
    assert mgr._owners == {"same": "agent:probe"}, mgr._owners
    same_tools = [n for n in reg.names if n.startswith("mcp__same__")]
    assert same_tools == ["mcp__same__probe"], same_tools
    assert reg.get("mcp__same__probe").description == "v2"
    assert caught, "同名覆盖必须 warning 可见"
    print("✅ 真实 aggregate：sync_global=False 仍清理旧 global owner -> agent 接管")


def test_aggregate_configs_agent_switch_same_name():
    """agent A same v1 -> agent B same v2：旧 A 先停，B 接管，无 already running。"""
    import deeparche.builtin.mcp as mcp_mod
    from deeparche.core.tools import ToolRegistry

    reg = ToolRegistry()
    mgr = mcp_mod.MCPManager(reg)
    started: list[tuple[str, str, str]] = []
    stopped: list[str] = []
    restarted: list[str] = []
    events: list[tuple[str, str, str, str] | tuple[str, str]] = []
    build = _install_fake_mcp_transport(
        mgr, started=started, stopped=stopped, restarted=restarted,
        events=events)

    first = mgr.aggregate_configs(
        [], [{"name": "same", "command": ["v1"]}],
        agent_scope="agent:a", build=build)
    assert all(ok for _name, ok, _err in first), first
    assert mgr._owners == {"same": "agent:a"}, mgr._owners
    assert started == [("same", "v1", "agent:a")], started
    same_tools = [n for n in reg.names if n.startswith("mcp__same__")]
    assert same_tools == ["mcp__same__probe"], same_tools
    assert reg.get("mcp__same__probe").description == "v1"

    started.clear()
    stopped.clear()
    events.clear()
    second = mgr.aggregate_configs(
        [], [{"name": "same", "command": ["v2"]}],
        agent_scope="agent:b", build=build)
    assert all(ok for _name, ok, _err in second), second
    assert not any("already running" in str(err)
                   for _name, _ok, err in second), second
    assert stopped == ["same"], stopped
    assert started == [("same", "v2", "agent:b")], started
    assert events == [("stop", "same"),
                      ("start", "same", "v2", "agent:b")], events
    assert mgr._owners == {"same": "agent:b"}, mgr._owners
    same_tools = [n for n in reg.names if n.startswith("mcp__same__")]
    assert same_tools == ["mcp__same__probe"], same_tools
    assert reg.get("mcp__same__probe").description == "v2", \
        "同名工具必须来自当前 agent（v2），不得残留旧 agent（v1）"
    print("✅ 真实 aggregate：agent A -> B 同名 -> 旧 A 先停、B 接管、无 already running")


def _tx_setup():
    """构造事务测试的最小运行态（无真实子进程）。"""
    from types import SimpleNamespace

    from deeparche.builtin import mcp as mcp_mod
    from deeparche.core.tools import ToolRegistry

    class _Sess:
        def __init__(self, name):
            self.name = name
            self.config = SimpleNamespace(name=name)
            self.closed = False

        def close(self):
            self.closed = True

    def _info(server, tool):
        return mcp_mod.MCPToolInfo(
            name=tool, description="", parameters={}, server_name=server)

    original = ToolRegistry()
    keep = _Sess("keep")
    old = _Sess("old")
    keep_cfg = mcp_mod.MCPServerConfig(name="keep", command=["x"])
    old_cfg = mcp_mod.MCPServerConfig(name="old", command=["old"])
    mgr = mcp_mod.MCPManager(original)
    mgr._servers.update({"keep": keep_cfg, "old": old_cfg})
    mgr._clients.update({"keep": keep, "old": old})
    mgr._tools.update({"keep": [_info("keep", "ping")],
                       "old": [_info("old", "bye")]})
    mgr._owners.update({"keep": "global", "old": "global"})
    original.add(name="mcp__keep__ping", description="k", fn=lambda: "k",
                 scope="mcp__keep")
    original.add(name="mcp__old__bye", description="o", fn=lambda: "o",
                 scope="mcp__old")
    return mcp_mod, original, mgr, keep, old, _Sess, _info


def test_config_transaction_commit_all_success():
    """事务 commit：复用未变、替换变更、新增、移除；全部成功才停旧/发布。"""
    mcp_mod, original, mgr, keep, old, _Sess, _info = _tx_setup()
    staged = {}

    def _stage(config):
        session = _Sess(config.name)
        staged[config.name] = session
        return session, [_info(config.name, "new")]

    mgr._stage_session = _stage

    def _build(s):
        return mcp_mod.MCPServerConfig(
            name=s["name"], command=list(s.get("command") or ["x"]))

    tx = mgr.prepare_reconcile_configs(
        [{"name": "keep"}, {"name": "new"}], [],
        agent_scope="agent:", build=_build)
    tx.stage()
    # stage 只启动新连接；旧运行态未被触碰。
    assert not old.closed and not keep.closed
    assert set(mgr._clients) == {"keep", "old"}, mgr._clients
    assert "new" in staged and not staged["new"].closed

    work = original.clone(copy_commands=True)
    results = tx.commit(work)
    assert sorted(n for n, _ok, _err in results) == ["keep", "new"], results
    assert not keep.closed, "未变更 server 不得重连"
    assert old.closed, "移除的旧 server 必须在 commit 关闭"
    assert not staged["new"].closed
    assert set(mgr._clients) == {"keep", "new"}, mgr._clients
    assert mgr._owners == {"keep": "global", "new": "global"}, mgr._owners
    # commit 只写 work；原注册表由 HotReloadManager 一次 restore 接管。
    assert {"mcp__keep__ping", "mcp__old__bye"} <= set(original.names)
    assert "mcp__new__new" in work.names and "mcp__old__bye" not in work.names
    original.restore(work.snapshot())
    assert set(original.names) == {"mcp__keep__ping", "mcp__new__new"}, \
        original.names
    print("✅ MCP 事务 commit（复用/替换/新增/移除；旧面在 work 提交屏障内保持）")


def test_config_transaction_stage_failure_preserves_surface():
    """stage 任一失败：abort 关闭已 staged 连接；旧运行态/旧工具面不变。"""
    mcp_mod, original, mgr, keep, old, _Sess, _info = _tx_setup()
    staged = []

    def _stage(config):
        if config.name == "bad":
            raise RuntimeError("stage boom")
        session = _Sess(config.name)
        staged.append(session)
        return session, [_info(config.name, "new")]

    mgr._stage_session = _stage

    def _build(s):
        return mcp_mod.MCPServerConfig(name=s["name"], command=["x"])

    tx = mgr.prepare_reconcile_configs(
        [{"name": "good"}, {"name": "bad"}], [],
        agent_scope="agent:", build=_build)
    try:
        tx.stage()
    except RuntimeError as exc:
        assert "stage boom" in str(exc), exc
    else:
        raise AssertionError("stage 失败未 fail-visible")
    tx.abort()
    assert staged and all(s.closed for s in staged), staged
    assert not keep.closed and not old.closed
    assert set(mgr._clients) == {"keep", "old"}, mgr._clients
    assert mgr._owners == {"keep": "global", "old": "global"}, mgr._owners
    assert set(original.names) == {"mcp__keep__ping", "mcp__old__bye"}, \
        original.names
    print("✅ MCP 事务 stage 失败（staged 关闭；旧面保持）")


def test_config_transaction_registration_failure_preserves_surface():
    """commit 注册阶段失败：旧会话未停、旧工具面不变；abort 清理 staged。"""
    mcp_mod, original, mgr, keep, old, _Sess, _info = _tx_setup()
    staged = {}

    def _stage(config):
        session = _Sess(config.name)
        staged[config.name] = session
        return session, [_info(config.name, "new")]

    mgr._stage_session = _stage

    def _fail_register(*args, **kwargs):
        raise RuntimeError("register boom")

    mgr._register_tool = _fail_register

    def _build(s):
        return mcp_mod.MCPServerConfig(name=s["name"], command=["x"])

    tx = mgr.prepare_reconcile_configs(
        [{"name": "new"}], [], agent_scope="agent:", build=_build)
    tx.stage()
    work = original.clone(copy_commands=True)
    try:
        tx.commit(work)
    except RuntimeError as exc:
        assert "register boom" in str(exc), exc
    else:
        raise AssertionError("commit 注册失败未 fail-visible")
    tx.abort()
    assert staged["new"].closed, "abort 必须关闭 staged 连接"
    assert not keep.closed and not old.closed, "旧会话不得被停"
    assert set(mgr._clients) == {"keep", "old"}, mgr._clients
    assert mgr._owners == {"keep": "global", "old": "global"}, mgr._owners
    assert set(original.names) == {"mcp__keep__ping", "mcp__old__bye"}, \
        original.names
    print("✅ MCP 事务 commit 注册失败（旧面保持；staged abort 清理）")


if __name__ == "__main__":
    tests = [
        test_handshake_timeout_no_orphan,
        test_normal_connect_and_call,
        test_manager_restart,
        test_call_tool_structured_content,
        test_build_mcp_server_config_matrix,
        test_connection_error_classifier,
        test_topology_rebuild_and_reconnect,
        test_stderr_head_tail,
        test_stop_all_survives_keyboard_interrupt,
        test_start_all_parallel_and_ordered,
        test_sync_configs_diff_and_scope,
        test_aggregate_configs_global_and_active_agent,
        test_default_cwd_normalization,
        test_default_cwd_start_all_and_sync_configs,
        test_make_mcp_manager_default_cwd_and_dump_dir,
        test_rebind_registry_replaces_scope_and_keeps_lazy,
        test_aggregate_configs_dedupes_global_agent_same_name,
        test_aggregate_configs_agent_overrides_global_same_name,
        test_aggregate_configs_cleans_stale_global_owner_without_global_sync,
        test_aggregate_configs_agent_switch_same_name,
        test_config_transaction_commit_all_success,
        test_config_transaction_stage_failure_preserves_surface,
        test_config_transaction_registration_failure_preserves_surface,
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
        print(f"\nMCP 测试: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\nMCP 测试全部通过 ✅（{len(tests)} 项）")
