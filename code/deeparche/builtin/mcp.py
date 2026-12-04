"""
MCP（Model Context Protocol）客户端——官方 SDK v2（mcp 2.0.0）

设计（对齐官方 SDK v2 架构，2026-07-28 规范）：
- 官方 `Client` + 传输替代自研 JSON-RPC（v1 手工实现已废弃——
  协议细节（版本协商/生命周期/传输/进程管理）全部委托官方，避免协议踩坑）；
  **传输（2026-09-15——远程支持）**：`command` → stdio（本地子进程）；
  `url` → Streamable HTTP（远程端点；headers 支持 ${ENV}——装配侧插值）
- 协议时代自动协商：`Client(mode="auto")` 先探测 2026-07-28 的 server/discover，
  老服务器（initialize 握手时代，如 playwright-mcp）自动回退握手——一个客户端连两代服务器
- 同步桥接：ToolRegistry 是同步接口——每服务器一个专用事件循环线程 + Client 常驻连接，
  工具调用经 run_coroutine_threadsafe 桥接（连接常驻，无每次重建开销）
- 自动重连（2026-09-15——连接态专项）：工具调用遇"明确连接态"异常 →
  后台指数退避重连（复用 stop+start 原语）；业务错误/调用超时/手动停止
  **不触发**（保守分类——不确定不自动；对齐 0.13 崩溃回收原则）
- 拓扑可见（2026-09-15——D0）：start/stop/restart/重连成功后回填 loop
  视图（与 lazy 激活同一回调）——手动重启不再残留旧工具引用
- 工具命名：mcp__{server}__{tool}（不变）

职责范围：
- 启动/停止 MCP 服务器（stdio 子进程 / 远程 HTTP 连接）
- 发现工具（client.list_tools）并注册到 ToolRegistry
- 路由工具调用到 MCP 服务器（client.call_tool）

不负责：
- 系统消息（由内核 ContextManager 管理）
- 缓存管理（工具 schema 是独立字段，不影响系统缓存）
"""

from __future__ import annotations

import asyncio
import json  # 2026-08-18（P1——structuredContent 序列化回文本）
import os
import shutil
import threading
import time
import warnings
from dataclasses import dataclass, replace
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Iterable

from mcp import Client, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client

from deeparche.core.command_grammar import CommandResult
from deeparche.core.tools import CommandDef, ToolRegistry
from deeparche.core.types import MCPServerConfig
from deeparche.builtin.limits import ToolLimits
from deeparche.builtin.output_store import store_preview
from deeparche.builtin.paging import paginate, render_page

#: 自动重连的退避封顶秒（指数退避上限）**单源**。
#: 2026-10-16 A2⑧：此前 `MCPManager.__init__` 的默认参数（60.0）与产品侧
#: `product/orch/app.py` 的 `or 60` 各写一份 ⇒ 双源；产品侧改为"未配置传
#: None ⇒ 由本常量兜底"。为什么 60：退避 1s×2^n，60s 已是"连接态异常"的
#: 合理上限——再长不如让用户 `/mcp restart` 显式重试。
#: 为什么不进 ToolLimits：那是 `[tools]` 域的映射面（键=字段名），而本值的
#: 产品配置面是 `[mcp] reconnect_backoff_max`——放进去会凭空多出第二个配置面。
DEFAULT_RECONNECT_BACKOFF_MAX = 60.0


def _make_http_client(headers: dict[str, str] | None):
    """MCP Streamable HTTP 传输客户端（SDK 官方工厂——headers/超时策略一致）。

    2026-09-15（远程传输）：mcp==2.0.0 精确钉版（pyproject）；官方工厂位于
    私有模块路径 `mcp.shared._httpx_utils`——**升级 SDK 时核对本函数**
    （路径/签名）。生命周期：SDK 不托管外部传入的 client（client_provided
    分支）——由 `_MCPSession._connect` 退出时负责关闭。
    """
    from mcp.shared._httpx_utils import create_mcp_http_client
    return create_mcp_http_client(headers=headers or None)


# 连接态异常类型集缓存（惰性构建——见 MCPManager._conn_exception_types）
_CONN_TYPES_CACHE: tuple = ()


# ============================================================
# MCP 工具信息与服务器配置
# ============================================================

@dataclass
class MCPToolInfo:
    """从 MCP 服务器发现的工具信息。"""
    name: str
    description: str
    parameters: dict[str, Any]
    server_name: str


# ============================================================
# _MCPSession —— 官方 SDK 会话（专用事件循环线程 + Client 常驻连接）
# ============================================================

class _StderrTail:
    """子进程 stderr 的**有界首尾捕获**（D02 2026-10-09；首尾 2026-10-10）。

    动机（实测）：MCP stdio 子进程（`npx -y @playwright/mcp@…`）的真实启动失败原因
    只出现在**它自己的 stderr**（`npm error code EPERM … path …_cacache\tmp\…`）；
    SDK 的 `stdio_client` 默认把它直接转发到父进程 stderr ⇒ 异常里只剩嵌套的
    「TaskGroup (1 sub-exception)」——**根因不可见**（违背既有纪律「失败路径仍带
    完整尾部」，对照 `.tasks/DOING/DSH宿主内核接入-路线与任务清单-20261001.md:195`）。

    实现：SDK 要求 `errlog` 是真正的 TextIO（会取 `fileno()` 给子进程）⇒ 用
    **真实临时文件**承接（写侧由子进程 fd 完成，读侧本进程回读**尾部有界窗口**）。
    `tail()` 绝不抛（诊断信息不得引发二次异常）。
    """

    def __init__(self, window: int = 8192, dir: str | None = None) -> None:
        # window（默认 8192 = 8KiB）：stderr 尾部回读窗口。2026-10-16 A2⑩
        # 补出处：实测 MCP 启动失败的真实原因（npx/npm 的 `npm error code
        # EPERM …` 链）远小于 2KiB，8KiB 足够覆盖且不把整段启动日志读进内存。
        # **仅诊断展示**——不参与任何判定（窗口不足不会改变行为，只少显示）。
        import tempfile
        self._window = window
        # 2026-10-10 事故：本文件（未加前缀的 `tmp*`）曾落进**仓库根**——
        # `_StderrTail` 未给 `dir=`，`TEMP` 对该进程不可用时 `gettempdir()`
        # 回退到 cwd（= 进程工作目录）⇒ 中间文件直接落在源码树/仓库根。
        # 改：显式 `dir=`；且**绝不落 cwd**（等于 cwd 时下沉到工作侧 `.tmp/` 子目录——
        # 该名字是平台中性的暂存约定，不含任何产品路径）。
        base = dir or os.environ.get("DACH_TEST_TMP") or tempfile.gettempdir()
        try:
            os.makedirs(base, exist_ok=True)
            if os.path.abspath(base) == os.path.abspath(os.getcwd()):
                base = os.path.join(base, ".tmp")
                os.makedirs(base, exist_ok=True)
        except OSError:
            base = tempfile.gettempdir()
        self._fh = tempfile.TemporaryFile(mode="w+", encoding="utf-8",
                                         errors="replace", newline="",
                                         dir=base)

    # ---- TextIO 协议（SDK 需要）----
    def fileno(self) -> int:
        return self._fh.fileno()

    def write(self, s: str) -> int:
        return self._fh.write(s)

    def flush(self) -> None:
        try:
            self._fh.flush()
        except Exception:                      # noqa: BLE001
            pass

    def close(self) -> None:
        try:
            self._fh.close()
        except Exception:                      # noqa: BLE001
            pass

    # ---- 诊断 ----
    def tail(self, n: int = 6) -> str:
        """尾部 n 行（薄委托 `head_tail(0, n)`）——**绝不抛**。"""
        return self.head_tail(head=0, tail=n)

    def head_tail(self, head: int = 4, tail: int = 4) -> str:
        """**首 head 行 + `…` + 末 tail 行**（去空行，` | ` 连接）——**绝不抛**。

        为什么首部也要（2026-10-10 实测——T32-#3）：npm/npx 这类工具的根因在
        **首部**（`npm error code EPERM` / `npm error path …_cacache\tmp\…`），
        而**末部是误导性建议**（"Log files were not written… / try running … as
        root"）——只取尾部会把根因整段截掉，把读的人引向错误方向。
        """
        try:
            self._fh.flush()
            self._fh.seek(0, 2)
            size = self._fh.tell()
            self._fh.seek(max(0, size - self._window))
            text = self._fh.read()
            lines = [x.strip() for x in text.splitlines() if x.strip()]
            if head <= 0:
                return " | ".join(lines[-tail:] if tail else lines)
            if len(lines) <= head + tail:
                return " | ".join(lines)
            return " | ".join([*lines[:head], "…", *lines[-tail:]])
        except Exception:                      # noqa: BLE001
            return ""


class _MCPSession:
    """单个 MCP 服务器的官方 SDK 会话。

    设计：
    - stdio_client(StdioServerParameters)：官方传输层（子进程启动/JSON-RPC 帧/
      进程树管理——Windows .cmd/.bat/.exe 命令归一由官方 get_windows_executable_command 处理）
    - Client(mode="auto")：自动协商协议时代（2026-07-28 discover 探测 +
      initialize 握手回退——兼容现有 2025 时代服务器）
    - 专用事件循环线程：Client 为 async API，ToolRegistry 为同步接口——
      调用经 run_coroutine_threadsafe 桥接；连接常驻（async with 生命周期
      由 keepalive Future 控制，close 时优雅退出）
    """

    def __init__(self, config: MCPServerConfig) -> None:
        self.config = config
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._client: Client | None = None
        self._connect_task: asyncio.Task | None = None
        self._keepalive: asyncio.Future | None = None
        self._ready = threading.Event()
        self._start_error: Exception | None = None
        self._closed = False

    # ---- 生命周期 ----

    def start(self) -> None:
        """启动事件循环线程并建立连接（阻塞至连接就绪或失败）。"""
        if self._closed:
            raise RuntimeError(f"MCP server '{self.config.name}' 已关闭")
        self._thread = threading.Thread(
            target=self._run_loop, name=f"mcp-{self.config.name}", daemon=True)
        self._thread.start()
        # 等待宽限（2026-08-14 生产就绪）：timeout + 10s——连接任务内的
        # wait_for(timeout) 与 SDK 取消盾清理（close stdin→等 2s→杀进程树
        # →reap 2s）合计约 timeout+6s；宽限让 _start_error 携带**精确原因**
        # （握手超时/启动失败）而非笼统"连接超时"。超宽限仍未就绪 = 异常
        # 极端（清理挂死）——按超时处理并触发 close 兜底
        if not self._ready.wait(timeout=self.config.timeout + 10):
            raise RuntimeError(f"MCP server '{self.config.name}' 连接超时")
        if self._start_error:
            raise RuntimeError(
                f"Failed to start MCP server '{self.config.name}': {self._start_error}"
                + (f"；子进程 stderr（首尾）: {_tail}"
                   if (_tail := self._stderr_tail()) else ""))

    def _stderr_tail(self, n: int = 6) -> str:
        """子进程 stderr **首尾**（D02——失败诊断用；缓冲不可用返回空串，绝不抛）。

        2026-10-10：由"仅尾部"改为"首尾都带"——npm 类工具的真因在首行，
        只取尾部会把根因截掉（实测见 `_StderrTail.head_tail` 说明）。
        """
        buf = getattr(self, "_errlog", None)
        return buf.head_tail() if buf is not None else ""

    def _run_loop(self) -> None:
        """事件循环线程主体。"""
        # D02（2026-10-09）：子进程 stderr 的**有界尾部捕获**（供失败信息附根因）
        self._errlog = _StderrTail()
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        try:
            self._connect_task = self._loop.create_task(self._connect())
            self._loop.run_forever()
        finally:
            # 取消未完成连接任务，关闭事件循环
            if self._connect_task and not self._connect_task.done():
                self._connect_task.cancel()
            try:
                pending = asyncio.all_tasks(self._loop)
                for t in pending:
                    t.cancel()
                if pending:
                    # 清理有界等待（2026-08-14 生产就绪）：此前 gather 无超时——
                    # SDK 传输取消盾本应有界完成，但防御兜底：清理挂死时不再
                    # 无限阻塞守护线程（等待 15s 后放弃——SDK 盾的每步等待
                    # 均 ≤2s，正常清理 2-4s 内完成，超时仅病理场景触发）
                    self._loop.run_until_complete(asyncio.wait_for(
                        asyncio.gather(*pending, return_exceptions=True),
                        timeout=15))
            except Exception:
                pass  # 有意静默：守护线程关闭清理——已尽力等待
            self._loop.close()

    async def _connect(self) -> None:
        """建立连接（Client + 传输，协议时代自动协商）。

        传输选择（2026-09-15——远程支持）：`config.url` 有 → Streamable
        HTTP（远程端点）；否则 stdio（子进程）。HTTP 客户端由本方法创建
        并**负责关闭**（SDK 只托管自建 client——`client_provided` 分支）。
        """
        http_client = None
        try:
            if self.config.url:
                http_client = _make_http_client(self.config.headers)
                transport = streamable_http_client(
                    self.config.url, http_client=http_client)
            else:
                command = self.config.command
                params = StdioServerParameters(
                    command=command[0] if command else "",
                    args=command[1:] if command else [],
                    env={**dict(os.environ), **(self.config.env or {})},
                    cwd=self.config.cwd,
                )
                transport = stdio_client(params, errlog=self._errlog)
            # Client 直接接受传输上下文管理器（官方 v2 API：
            # "Client takes ... any transport context manager such as stdio_client(...)"）；
            # __aenter__ 自动连接 + 协商协议时代（mode="auto"）
            self._client = Client(transport, mode="auto")
            # 握手超时（2026-08-14 生产就绪）：wait_for 在**连接任务内**强制
            # 握手期限——此前 start() 侧超时只抛异常不取消任务（连接任务
            # 悬置到 close() 才清理——若调用方漏 close 则线程+子进程泄漏）。
            # 任务内超时：任务自行完成（无残留 pending）+ TimeoutError 被
            # 记录为 start_error（start() 报精确原因）；SDK stdio 传输自带
            # 取消盾（close stdin → 等待 → 杀进程树——每步有界等待）保证
            # 子进程终止（Windows Job Object / POSIX 进程树终止）
            await asyncio.wait_for(
                self._client.__aenter__(), timeout=self.config.timeout)
            self._keepalive = asyncio.get_running_loop().create_future()
            self._ready.set()
            try:
                await self._keepalive  # 保持连接直到 close
            finally:
                await self._client.__aexit__(None, None, None)
        except asyncio.TimeoutError:
            self._start_error = RuntimeError(
                f"握手超时（{self.config.timeout}s）——服务器未响应 initialize")
            self._ready.set()
        except Exception as exc:
            self._start_error = exc
            self._ready.set()
        finally:
            # 自有 http client 生命周期自理（SDK 不托管）——尽力关闭
            if http_client is not None:
                try:
                    await http_client.aclose()
                except Exception:
                    pass

    def close(self) -> None:
        """关闭会话（优雅：触发 keepalive → 连接清理 → 停循环 → 线程退出）。

        **中断安全**（2026-10-13 用户实测缺陷——"退出时 Ctrl+C 打印 traceback"）：
        本方法在**进程退出路径**被调用（CLI 的 Ctrl+C / EOF / `/quit`、服务面
        `close()`）。用户此时再按一次 Ctrl+C，`future.result()` 内部会停在
        `threading.Condition.wait()`，`KeyboardInterrupt` **在那里抛出**；而
        `KeyboardInterrupt` 继承 `BaseException`、**不是** `Exception` ⇒ 旧的
        `except Exception` 放它冒泡到调用方，退出时打印整段 traceback。
        清理是**尽力而为**语义 ⇒ 两处等待各自兜底 `BaseException`，且被中断后
        **仍继续**停循环 + join（不留悬挂的事件循环线程 / 子进程）。
        """
        if self._closed:
            return
        self._closed = True
        if self._loop and self._loop.is_running():
            try:
                # 触发 _connect 的 keepalive 完成 → with 清理（client/stdio 进程终止）
                asyncio.run_coroutine_threadsafe(self._shutdown(), self._loop).result(
                    timeout=self.config.timeout)
            except BaseException:                                # noqa: BLE001
                pass        # 含 KeyboardInterrupt——退出路径不得冒泡（见 docstring）
            try:
                self._loop.call_soon_threadsafe(self._loop.stop)
            except BaseException:                                # noqa: BLE001
                pass
        if self._thread:
            try:
                self._thread.join(timeout=5)
            except BaseException:                                # noqa: BLE001
                pass

    async def _shutdown(self) -> None:
        """触发连接优雅退出并等待清理完成。"""
        keep = self._keepalive
        if keep and not keep.done():
            keep.set_result(None)
        task = self._connect_task
        if task and not task.done():
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=self.config.timeout)
            except Exception:
                pass

    # ---- 同步桥接（ToolRegistry 调用入口）----

    def _run_sync(self, coro):
        """协程 → 同步结果（事件循环线程桥接）。

        M11：超时取消协程——future.result(timeout) 超时后协程仍在循环线程运行
        （慢工具请求堆积、结果丢弃）；超时即取消，避免孤儿请求。
        """
        if not self._loop or not self._loop.is_running() or self._client is None:
            raise RuntimeError(f"MCP server '{self.config.name}' 未连接")
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        try:
            return future.result(timeout=self.config.tool_timeout)
        except TimeoutError:
            # 取消未完成协程（事件循环线程安全：run_coroutine_threadsafe 取消）
            future.cancel()
            raise RuntimeError(
                f"MCP server '{self.config.name}' 工具调用超时（{self.config.tool_timeout}s）")

    def list_tools(self) -> list[MCPToolInfo]:
        """发现工具列表（tools/list）。"""
        result = self._run_sync(self._client.list_tools())
        tools = []
        for t in result.tools:
            tools.append(MCPToolInfo(
                name=t.name,
                description=getattr(t, "description", "") or "",
                parameters=getattr(t, "input_schema", {"type": "object", "properties": {}})
                or {"type": "object", "properties": {}},
                server_name=self.config.name,
            ))
        return tools

    def call_tool(self, tool_name: str, arguments: dict) -> str:
        """调用工具（tools/call），返回文本结果。"""
        result = self._run_sync(self._client.call_tool(tool_name, arguments))
        # v2 结果：content 块数组 + is_error（工具执行错误标记）
        # 2026-08-18（P1——structuredContent 提取——2026-07-28 规范）：
        # 服务器可返回结构化结果（structuredContent——符合工具 outputSchema
        # 的 JSON 值）——"不能把应该有的东西丢失"——结构化结果优先序列化
        # 回文本；text 兼容层保留（服务器可只回 text 块——向后兼容）
        structured = getattr(result, "structuredContent", None)
        if structured is not None:
            text = json.dumps(structured, ensure_ascii=False)
        else:
            texts = [p.text for p in (result.content or [])
                     if getattr(p, "type", "") == "text"]
            text = "\n".join(texts) if texts else str(result)
        if getattr(result, "is_error", False):
            # C2：MCP 侧错误经哨兵结构化（模型文案保持原状）
            from deeparche.core.errors import ToolError
            raise ToolError(text or "未知错误")
        return text


# ============================================================
# MCPManager — MCP 服务器生命周期管理
# ============================================================

class MCPManager:
    """MCP 服务器生命周期管理（官方 SDK v2 会话）。

    设计原理：
    - 启动/停止 MCP 服务器（stdio 子进程 / Streamable HTTP 远程连接——
      2026-09-15 远程传输）
    - 发现工具并注册到 ToolRegistry
    - 自动重连（2026-09-15——连接态分类触发，后台退避；手动操作优先）
    - 工具命名格式：mcp__{server}__{tool}
    - 路由工具调用到对应的 MCP 服务器

    使用示例：
        >>> manager = MCPManager(registry)
        >>> manager.start_server(MCPServerConfig(
        ...     name="browser",
        ...     command=["npx", "-y", "@playwright/mcp@0.0.38"],
        ... ))
        >>> # 现在 registry 有 mcp__browser__browser_navigate 等工具
        >>> manager.stop_server("browser")
    """

    def __init__(self, registry: ToolRegistry, *,
                 output_dump_dir: str | None = None,
                 default_cwd: str | None = None,
                 limits: ToolLimits | None = None,
                 auto_reconnect: bool = True,
                 reconnect_backoff_max: float | None = None) -> None:
        """初始化 MCP 管理器。

        参数：
            registry: 工具注册表
            output_dump_dir: MCP 工具超预算结果的落盘目录
                （None = 可见截断——装配方注入）
            default_cwd: stdio 子进程的默认工作目录（装配方注入 work_dir）；
                未配置 cwd 的 server 用此值，相对 cwd 以它为基准，
                绝对 cwd 保持不变；None = 沿用进程 cwd（直接库用法）
            limits: 工具默认值（None = ToolLimits() 单源默认）
            auto_reconnect: 自动重连开关（2026-09-15——韧性类默认开）
            reconnect_backoff_max: 重连退避上限秒（指数退避封顶）；
                None = 单源默认 `DEFAULT_RECONNECT_BACKOFF_MAX`（60.0）
                ——A2⑧ 2026-10-16：此前本参数自带 60.0 字面量（与产品侧双源）
        """
        self._registry = registry
        self._default_cwd = str(default_cwd) if default_cwd else None
        self._servers: dict[str, MCPServerConfig] = {}
        self._clients: dict[str, _MCPSession] = {}
        self._tools: dict[str, list[MCPToolInfo]] = {}
        # 归属（owner）记账（2026-10-13——热更新差量同步的前提）：name → scope
        # （"global" = 全局 `[[mcp.servers]]`；"agent:<name>" = 智能体级预设）。
        # 为什么需要：`sync_configs` 只能差量同步**本 scope** 的 server——
        # 否则全局配置同步会**误停**智能体级连接（此前 `agents.py` 注释登记的
        # "切出残留 / 误断"边界由此闭合）。
        self._owners: dict[str, str] = {}
        self._dump_dir = output_dump_dir
        self._lim = limits or ToolLimits()
        # lazy 暴露（2026-09-15——阈值 0=禁用）：超阈值服务器的工具**不注册**
        # 独立工具（防万级 schema 撑爆请求体）——存于此，经 mcp_find 检索后
        # **激活**（走与 eager 完全相同的注册路径 → 权限/审批/落盘同源——
        # 单路径；故不提供 mcp_call 第二执行入口）
        self._lazy: dict[str, dict[str, MCPToolInfo]] = {}
        self._on_tools_changed = None      # 视图回填回调（装配注入）
        # 变更可见性（A5）：聚合表 + 待推送 + 基线（与 SkillManager 同规）
        self._lock = threading.Lock()
        self._changes: dict[str, dict] = {}
        self._pending: dict[str, dict] = {}
        self._has_baseline = False
        # 自动重连（2026-09-15 D2——连接态专项）：默认开启；仅"明确连接态"
        # 异常触发（保守分类）；退避封顶；每服务器 token 去重（手动
        # stop/restart/start 作废旧重连——防"复活"已停止服务器）
        self._auto_reconnect = bool(auto_reconnect)
        # 退避上限：None（未注入）⇒ 走单源常量（A2⑧——此前本处默认参数自带
        # 60.0，产品侧 `or 60` 又一份 ⇒ 双源）
        _backoff = (DEFAULT_RECONNECT_BACKOFF_MAX
                    if reconnect_backoff_max is None else reconnect_backoff_max)
        self._reconnect_backoff_max = max(1.0, float(_backoff))
        self._reconnect_tokens: dict[str, object] = {}
        self._reconnect_state: dict[str, dict] = {}
        self._reconnect_stop = threading.Event()
        self._closing = False              # stop_all 置位（停重连+免回填）

    def set_on_tools_changed(self, cb) -> None:
        """视图回填回调（激活新工具后由产品重建 loop 视图——单源）。"""
        self._on_tools_changed = cb

    @property
    def registry(self) -> ToolRegistry:
        """当前工具注册表目标（通用读面；换目标统一走 `rebind_registry`）。"""
        return self._registry

    def rebind_registry(self, registry: ToolRegistry, *,
                        clear_scopes: Iterable[str] = ()) -> None:
        """把已连接服务器的工具重注册到新的 scoped registry（不重新握手）。

        0.50.0 Phase 3：scoped registry 在切换/热重载时重建，MCP 连接
        生命周期不应随之重建。这里只换目标注册表并把已发现工具按原权限
        声明重新注册；lazy 元工具在需要时补齐。

        2026-12-01（scope 替换）：目标的旧 `mcp__<server>` 工具先整组清理
        再注册——热重载副本已含旧 MCP 工具，直接 `add()` 会触发同名覆盖
        告警。`clear_scopes` 是通用 server 名集合：调用方在失败回滚时显式
        传"受影响 server"，用于清掉原注册表上已关闭 session 的 stale 工具；
        仍连接的工具随后按当前发现结果重新注册。

        本方法只依赖 core `ToolRegistry`；不读取任何产品层状态。
        """
        self._registry = registry
        for name in clear_scopes or ():
            registry.unregister_scope(f"mcp__{name}")
        for server, tools in list(self._tools.items()):
            session = self._clients.get(server)
            if session is None:
                continue
            with self._lock:
                lazy_names = set((self._lazy.get(server) or {}).keys())

            def _register_all(target: ToolRegistry, *,
                              _server: str = server,
                              _session: Any = session,
                              _tools: list[MCPToolInfo] = tools,
                              _lazy_names: set[str] = lazy_names) -> None:
                for info in _tools:
                    if info.name in _lazy_names:
                        continue        # lazy 未激活工具不得被重绑定提前物化
                    self._register_tool(_server, _session, info,
                                        registry=target)

            registry.replace_scope(f"mcp__{server}", _register_all)
        with self._lock:
            has_lazy = bool(self._lazy)
        if has_lazy:
            self._ensure_lazy_tools(notify=False)

    def _lazy_threshold(self) -> int:
        return int(getattr(self._lim, "mcp_lazy_threshold", 0) or 0)

    def _record_change(self, name: str, action: str) -> None:
        """记录变更（调用方持锁）：按名称聚合 + 上限（0=不限）。"""
        entry = {"name": name, "action": action, "at": time.time(), "count": 1}
        prev = self._changes.pop(name, None)
        if prev is not None:
            entry["count"] = int(prev.get("count", 1)) + 1
        self._changes[name] = entry
        p = self._pending.pop(name, None)
        if p is not None:
            e2 = dict(entry)
            e2["count"] = int(p.get("count", 1)) + 1
            self._pending[name] = e2
        else:
            self._pending[name] = dict(entry)
        cap = int(getattr(self._lim, "change_log_max", 0) or 0)
        if cap > 0:
            while len(self._changes) > cap:
                self._changes.pop(next(iter(self._changes)))
            while len(self._pending) > cap:
                self._pending.pop(next(iter(self._pending)))

    def changes(self, *, limit: int = 0, offset: int = 0) -> list[dict]:
        """聚合变更表（最近优先——分页由调用方渲染）。"""
        with self._lock:
            entries = list(self._changes.values())[::-1]
        page, _t, _o = paginate(entries, top=limit, offset=offset)
        return page

    def changes_total(self) -> int:
        with self._lock:
            return len(self._changes)

    def take_pending(self) -> list[dict]:
        """取走待推送变更（前端回合边界调用——取后清空）。"""
        with self._lock:
            entries = list(self._pending.values())
            self._pending = {}
        return entries

    def snapshot(self) -> dict:
        """能力快照：{server: [工具名排序]}（含 lazy 未激活工具）。"""
        with self._lock:
            out = {}
            for name in self._servers:
                names = [t.name for t in self._tools.get(name, [])]
                names += list(self._lazy.get(name, {}).keys())
                out[name] = sorted(set(names))
            return out

    def apply_snapshot(self, prev: dict | None) -> list[dict]:
        """与上次快照对比（启动同步）→ 记录变更，返回条目。"""
        prev = {k: sorted(v or []) for k, v in dict(prev or {}).items()}
        cur = self.snapshot()
        entries = []
        with self._lock:
            for name in cur:
                if name not in prev:
                    self._record_change(name, "added")
                    entries.append(dict(self._changes[name]))
                elif prev[name] != cur[name]:
                    self._record_change(name, "updated")
                    entries.append(dict(self._changes[name]))
            for name in prev:
                if name not in cur:
                    self._record_change(name, "removed")
                    entries.append(dict(self._changes[name]))
        return entries

    def _cmd_dispatch(self, arg: str) -> str:
        """直接调用适配：结构判定复用唯一 grammar（不再 split 子命令）。"""
        from deeparche.core.command_grammar import parse
        parsed = parse(_mcp_command_grammar(), f"/mcp {arg or ''}".strip())
        if parsed.errors:
            first = parsed.errors[0]
            if first.code == "missing_value":
                return "用法: mcp restart <名称>（先 mcp 查看服务器名）"
            return first.message
        sub = parsed.subcommands[0] if parsed.subcommands else "list"
        if sub == "restart":
            name = parsed.positionals[0]
            try:
                tools = self.restart(name)
                return (f"已重启 {name}: {len(tools)} 个工具"
                        f"（{', '.join(t.name for t in tools[:5])}"
                        f"{'...' if len(tools) > 5 else ''}）")
            except Exception as exc:
                return f"重启失败: {exc}"
        return _render_mcp_servers(self)

    # ---- 视图回填（2026-09-15 D0——拓扑可见）----

    def _notify_tools_changed(self) -> None:
        """视图回填通知（生命周期/激活变化——异常不阻断；关闭期跳过）。"""
        if self._closing:
            return
        cb = self._on_tools_changed
        if cb is None:
            return
        try:
            cb()
        except Exception:
            pass  # 回填失败不阻断生命周期操作（下次变化/激活重试）

    def _normalize_config(self, config: MCPServerConfig) -> MCPServerConfig:
        """把 stdio 子进程 cwd 统一到装配方 work_dir（PROP-000086）。

        语义（只影响 cwd，不改 schema/HTTP/argv）：
        - cwd 未配置 → `default_cwd`（None = 保持进程 cwd 的旧库行为）；
        - cwd 相对路径 → 以 `default_cwd` 为基准拼接；
        - cwd 绝对路径 → 原样保留。
        返回新配置（不原地改写；已是目标值则原样返回）。
        """
        cwd = config.cwd
        if cwd is None:
            cwd = self._default_cwd
        elif not os.path.isabs(cwd) and self._default_cwd:
            cwd = os.path.join(self._default_cwd, cwd)
        if cwd == config.cwd:
            return config
        return replace(config, cwd=cwd)

    def start_server(self, config: MCPServerConfig, *,
                     scope: str = "global") -> list[MCPToolInfo]:
        """启动 MCP 服务器并注册工具（公开入口）。

        2026-09-15：机械部分拆入 `_start_internal`（重连循环复用单源；
        不作废自身 token）——公开入口作废该服务器旧重连 + 回填视图（D0）。

        参数：
            config: MCP 服务器配置
            scope: 归属（"global" = 全局 `[[mcp.servers]]`；"agent:<name>" =
                智能体级预设）——记入 owner 账本（2026-10-13）⇒ 热更新
                `sync_configs` 只差量同步**本 scope**，不误停别的 scope 的连接。

        返回：
            发现的工具列表

        异常：
            ValueError: 服务器已运行
            RuntimeError: 启动失败
        """
        self._reconnect_tokens.pop(config.name, None)
        self._reconnect_state.pop(config.name, None)
        config = self._normalize_config(config)
        tools = self._start_internal(config)
        # 归属记账（成功启动后才记——失败不留半态；`stop_server` 时清理）
        self._owners[config.name] = str(scope or "global")
        self._notify_tools_changed()
        return tools

    def start_all(self, servers: list[dict], *, build: Any,
                  parallel: bool = True) -> list[tuple[str, bool, str]]:
        """**批量启动 MCP 服务器**（单源——并行 + 结果收集）——2026-10-13 P1。

        为什么需要（启动优化实测）：批量启动此前在**三处各自 for 循环**
        （`orch/bootstrap.py` 主装配 · `product/orch/assembly.py` 子实例 ·
        `product/orch/agents.py` 预设激活）——同一能力三处实现（违反
        `ROADMAP` §零 "路径单一"），且**串行**：每个 server 4.8–5.4s 相加
        （实测两个 = 9.67s，占启动总耗时 ~50%）。

        并行安全：每个 server 自带独立事件循环线程（`_MCPSession`），互不共享
        运行态；工具注册走 `ToolRegistry` 的锁 ⇒ 并行启动无共享写竞争。
        实测收益（同机同配置）：**串行 9.67s → 并行 5.81s（-40%）**。

        Args:
            servers: 原始配置 dict 列表（**由调用方给出**——`build` 由调用方注入
                ⇒ 本层不依赖 orch 的 `build_mcp_server_config`，分层方向不变）
            build: `dict -> MCPServerConfig`（依赖注入；构建失败按该项失败计）
            parallel: True = 并行（默认）；False = 串行（保留既有语义/调试用）

        Returns:
            `[(name, ok, error), ...]`——**顺序与 `servers` 一致**（确定性）；
            单点失败**不阻断**其余（与既有逐处语义一致，由调用方决定展示/告警）。
        """
        results: list[tuple[str, bool, str]] = []

        def _one(srv: dict) -> tuple[str, bool, str]:
            if not isinstance(srv, dict) or not srv.get("name"):
                return ("", True, "")          # 非法项：跳过（既有语义）
            name = str(srv.get("name"))
            try:
                self.start_server(self._normalize_config(build(srv)))
                return (name, True, "")
            except Exception as exc:           # noqa: BLE001
                return (name, False, str(exc))

        if not parallel or len(servers) <= 1:
            results = [_one(s) for s in servers]
        else:
            with ThreadPoolExecutor(
                    max_workers=min(len(servers), 8),
                    thread_name_prefix="mcp-start") as pool:
                results = list(pool.map(_one, servers))
        return [r for r in results if r[0]]   # 过滤非法项（空名）

    def sync_configs(self, servers: list[dict], *, build: Any,
                     scope: str = "global",
                     parallel: bool = True) -> list[tuple[str, bool, str]]:
        """**按配置差量同步**某 scope 的 MCP 服务器（2026-10-13——热更新单源）。

        为什么需要（用户 2026-10-13 报障）：此前的热重载 refresh 只对**已存在**的
        server 调 `restart(name)` ⇒ **新增的 server 永不生效**（抛"未运行"被静默
        吞掉）、**删除的 server 残留**。差量同步把"配置 ↔ 运行态"对齐：

        - 配置有、运行态无 ⇒ `start_server`（**新增即生效**）
        - 配置无、运行态有（且属本 scope）⇒ `stop_server`（移除即断开）
        - 两边都有但配置变了 ⇒ `restart`（复用既有重启路径）

        **scope 隔离**（owner 账本）：只处理**本 scope** 的 server ⇒ 全局配置同步
        不会误停"智能体级（`agent:<name>`）"的连接（`agents.py` 注释登记的
        "切出残留 / 误断"边界由此闭合）。

        Args:
            servers: 最新配置 dict 列表（调用方给；`build` 注入 ⇒ 分层方向不变）
            build: `dict -> MCPServerConfig`（解析失败按该项失败计，不阻断其余）
            scope: 归属（"global" / "agent:<name>"……）——只同步本 scope
            parallel: 新增项并行启动（与 `start_all` 同源语义）

        Returns:
            `[(name, ok, error)]`——含移除 / 新增 / 重启三类动作的结果。
        """
        results: list[tuple[str, bool, str]] = []
        target: dict[str, MCPServerConfig] = {}
        for srv in servers or []:
            if not isinstance(srv, dict) or not srv.get("name"):
                continue
            _name = str(srv["name"])
            try:
                target[_name] = self._normalize_config(build(srv))
            except Exception as exc:                             # noqa: BLE001
                results.append((_name, False, f"配置解析失败：{exc}"))
        current = {n for n, sc in self._owners.items() if sc == scope}

        # ① 移除（运行态有、配置无）——先断开，避免"新旧并存"
        for name in sorted(current - set(target)):
            try:
                self.stop_server(name)
                results.append((name, True, ""))
            except Exception as exc:                             # noqa: BLE001
                results.append((name, False, str(exc)))

        # ② 新增（配置有、运行态无）——**本次修复的核心**：新增即生效
        to_start = [target[n] for n in sorted(set(target) - current)]
        if to_start:
            if parallel and len(to_start) > 1:
                with ThreadPoolExecutor(max_workers=min(len(to_start), 8),
                                        thread_name_prefix="mcp-sync") as pool:
                    for cfg, (ok, err) in zip(
                            to_start,
                            pool.map(lambda c: self._start_scoped(c, scope),
                                     to_start)):
                        results.append((cfg.name, ok, err))
            else:
                for cfg in to_start:
                    ok, err = self._start_scoped(cfg, scope)
                    results.append((cfg.name, ok, err))

        # ③ 变更（两边都有但配置不同）——重启（复用既有路径；owner 保留）
        # 必须用**新配置**重启：restart 默认取运行态配置，配置变更场景
        # （cwd/command/env 等）需显式注入 target，否则变更永不生效。
        for name in sorted(set(target) & current):
            old = self._servers.get(name)
            if old is not None and old != target[name]:
                try:
                    self.restart(name, config=target[name])
                    results.append((name, True, ""))
                except Exception as exc:                         # noqa: BLE001
                    results.append((name, False, str(exc)))
        return results

    def aggregate_configs(
            self, global_servers: list[dict], agent_servers: list[dict], *,
            agent_scope: str, build: Any,
            sync_global: bool = True, parallel: bool = True,
    ) -> list[tuple[str, bool, str]]:
        """**MCP 聚合入口**（P2a 2026-11-30——global + active agent 单点）。

        语义：
        - `global_servers` → scope `"global"`（`sync_global=False` 时跳过——
          调用方已同步过全局，避免每次重建都重跑差量）；
        - `agent_servers` → 当前 active agent scope（`"agent:<name>"`；
          无 active 时为 `"agent:"`）；
        - 其余 `agent:*` scope（旧 active / 已切出预设）→ 以空配置差量
          同步（断开并清理，不误停 global）。

        `scope` 隔离仍由 `sync_configs` 的 owner 账本提供；本方法只负责
        "把哪几组配置聚合到哪些 owner"，不引入第二套连接实现。

        同名覆盖（2026-12-01）：当前 agent 声明的 server 只允许一个 owner。

        - global 与当前 agent 同名：**agent 覆盖 global**——global 同名项让位
          （从全局差量中移除，旧 global owner 断开），agent 同名项在当前
          agent scope 启动。这是真实配置冲突，必须可见：`RuntimeWarning`
          点名冲突 server。
        - agent→agent 同名切换：旧 agent owner 在**当前 agent sync 之前**
          停止，再由当前 agent 启动，随后末尾的空配置差量清理旧 agent 的
          其余 server。旧 owner/会话不先停会占用 `_clients`，使当前 agent
          启动抛 "already running" 伪失败。

        两类覆盖都只允许一个 owner 注册 `mcp__<server>__*`，避免两份工具。
        """
        results: list[tuple[str, bool, str]] = []

        def _names(servers: Any) -> set[str]:
            return {str(s["name"]) for s in (servers or ())
                    if isinstance(s, dict) and s.get("name")}

        duplicates = sorted(_names(global_servers) & _names(agent_servers))
        current = str(agent_scope or "agent:")
        if duplicates:
            warnings.warn(
                f"[MCP] server 名称同时出现在 global 与当前 agent，"
                f"按 agent 覆盖 global：{duplicates}",
                RuntimeWarning, stacklevel=2)
            global_servers = [
                s for s in (global_servers or ())
                if not (isinstance(s, dict) and str(s.get("name") or "")
                        in duplicates)]

        # 当前 agent 声明的每个 server 只允许当前 owner：global 或旧 agent 的
        # 同名 owner 必须在 sync 前断开。否则 `_start_internal` 看到
        # `_clients` 仍被占用，会抛 "already running"（agent→agent 切换）；
        # sync_global=False 时差量同步不会处理旧 global 同名项，也必须在此
        # 显式停止。旧 agent 的其余非同名 server 由末尾空配置差量清理。
        for name in sorted(_names(agent_servers)):
            owner = self._owners.get(name)
            if owner and owner != current:
                try:
                    self.stop_server(name)
                    results.append((name, True, ""))
                except Exception as exc:                     # noqa: BLE001
                    results.append((name, False, str(exc)))

        if sync_global:
            results.extend(self.sync_configs(
                global_servers, build=build, scope="global", parallel=parallel))
        results.extend(self.sync_configs(
            agent_servers, build=build, scope=current, parallel=parallel))
        owners = {str(v) for v in self._owners.values()
                  if isinstance(v, str)}
        for owner in sorted(
                o for o in owners
                if o.startswith("agent:") and o != current):
            results.extend(self.sync_configs(
                [], build=build, scope=owner, parallel=parallel))
        return results

    # ---- hot_reload 专用事务（P4 2026-12-02）----------------------------
    def prepare_reconcile_configs(
            self, global_servers: list[dict], agent_servers: list[dict], *,
            agent_scope: str, build: Any, parallel: bool = True,
    ) -> "MCPConfigTransaction":
        """准备 hot_reload MCP 事务（prepare：目标配置 + 旧状态快照）。

        与 `aggregate_configs` 的区别：本方法**不触碰运行态/注册表**，只解析
        目标配置并返回事务对象；由 `stage()` 启动新连接、`commit()` 原子发布、
        `abort()` 丢弃 staged 连接。普通聚合仍走 `aggregate_configs`（保留
        partial 诊断语义）。
        """
        results: list[tuple[str, bool, str]] = []
        current = str(agent_scope or "agent:")

        def _names(servers: Any) -> set[str]:
            return {str(s["name"]) for s in (servers or ())
                    if isinstance(s, dict) and s.get("name")}

        duplicates = sorted(_names(global_servers) & _names(agent_servers))
        if duplicates:
            warnings.warn(
                f"[MCP] server 名称同时出现在 global 与当前 agent，"
                f"按 agent 覆盖 global：{duplicates}",
                RuntimeWarning, stacklevel=2)
            global_servers = [
                s for s in (global_servers or ())
                if not (isinstance(s, dict) and str(s.get("name") or "")
                        in duplicates)]

        desired: dict[str, tuple[MCPServerConfig, str]] = {}
        for group, owner in ((global_servers, "global"),
                             (agent_servers, current)):
            for srv in group or ():
                if not isinstance(srv, dict) or not srv.get("name"):
                    continue
                name = str(srv["name"])
                try:
                    config = self._normalize_config(build(srv))
                except Exception as exc:                         # noqa: BLE001
                    results.append((name, False, f"配置解析失败：{exc}"))
                    continue
                desired[name] = (config, owner)
        if results:
            detail = "；".join(f"{n}: {err}" for n, _ok, err in results)
            raise RuntimeError(f"MCP 配置解析失败：{detail}")
        return MCPConfigTransaction(self, desired, parallel=parallel)

    def _stage_session(self, config: MCPServerConfig) -> tuple[Any, list[MCPToolInfo]]:
        """启动一个**未发布**的 MCP 会话（事务 stage 的可覆盖点）。"""
        session = _MCPSession(config)
        try:
            session.start()
            tools = session.list_tools()
        except BaseException:
            try:
                session.close()
            except BaseException:                                # noqa: BLE001
                pass
            raise
        return session, tools

    def _discard_running(self, name: str, *, record: bool = False) -> None:
        """丢弃运行态条目（**不触碰任何注册表**——事务提交/中止共用）。"""
        session = self._clients.pop(name, None)
        self._servers.pop(name, None)
        self._tools.pop(name, None)
        self._lazy.pop(name, None)
        self._owners.pop(name, None)
        self._reconnect_tokens.pop(name, None)
        self._reconnect_state.pop(name, None)
        if session is not None:
            try:
                session.close()
            except BaseException:                                # noqa: BLE001
                pass
        if record and self._has_baseline:
            self._record_change(name, "removed")

    def _start_scoped(self, config: MCPServerConfig,
                      scope: str) -> tuple[bool, str]:
        """启动并记归属（`sync_configs` 用——失败不抛，返回 `(ok, error)`）。"""
        try:
            self.start_server(config, scope=scope)
            return True, ""
        except Exception as exc:                                 # noqa: BLE001
            return False, str(exc)

    def _start_internal(self, config: MCPServerConfig) -> list[MCPToolInfo]:
        """机械启动 + 注册（原 start_server body——重启/重连共用单源）。"""
        if config.name in self._clients:
            raise ValueError(f"MCP server '{config.name}' already running")

        scope = f"mcp__{config.name}"
        # 2026-12-01：启动/重启/重连共用——先清该 server 旧 scope，再整组注册。
        # 预期刷新不产生同名覆盖告警；start 失败也不保留旧 scope 的 stale 工具。
        self._registry.unregister_scope(scope)
        session = _MCPSession(config)
        try:
            session.start()
            tools = session.list_tools()

            # lazy 判定（2026-09-15——阈值 0=禁用=始终全量注册）：
            # 工具数超阈值 → 不注册独立工具（万级 schema 防护），经
            # mcp_find 检索+激活（激活走同一注册路径——权限同源）
            _thr = self._lazy_threshold()
            if _thr > 0 and len(tools) > _thr:
                with self._lock:
                    self._lazy[config.name] = {t.name: t for t in tools}
                    self._servers[config.name] = config
                    self._clients[config.name] = session
                    self._tools[config.name] = tools
                    if self._has_baseline:
                        self._record_change(config.name, "added")
                    self._has_baseline = True
                self._ensure_lazy_tools()
                return tools

            # 注册到 ToolRegistry（eager——与激活共用 _register_tool）。
            # replace_scope 保证整组替换：中途失败回滚到本次 start 前（已清空）
            # 的状态，绝不恢复旧的 stale 定义。
            def _register_all(target: ToolRegistry) -> None:
                for tool in tools:
                    self._register_tool(config.name, session, tool,
                                        registry=target)

            self._registry.replace_scope(scope, _register_all)

            with self._lock:
                self._servers[config.name] = config
                self._clients[config.name] = session
                self._tools[config.name] = tools
                if self._has_baseline:
                    self._record_change(config.name, "added")
                self._has_baseline = True

            return tools

        except Exception as exc:
            session.close()
            # 启动/注册失败不保留该 server 的任何工具（stale 闭包指向已关闭
            # session = 看得到、不可用；诚实清空）。
            self._registry.unregister_scope(scope)
            # D02（2026-10-09）：内层 `_MCPSession.start` 已加过同一前缀时**不重复包装**
            # （实测曾出现「Failed to start … : Failed to start … : TaskGroup…」同句两遍）。
            _detail = str(exc)
            _prefix = f"Failed to start MCP server '{config.name}':"
            raise RuntimeError(_detail if _detail.startswith(_prefix)
                               else f"{_prefix} {_detail}") from exc

    def stop_server(self, name: str) -> int:
        """停止 MCP 服务器并移除所有工具（公开入口）。返回移除的工具数量。

        2026-09-15：机械部分拆入 `_stop_internal`（重连循环复用单源）；
        公开入口作废该服务器重连 + 回填视图（D0）。

        参数：
            name: 服务器名称

        返回：
            移除的工具数量
        """
        self._reconnect_tokens.pop(name, None)
        self._reconnect_state.pop(name, None)
        count = self._stop_internal(name)
        self._notify_tools_changed()
        return count

    def _stop_internal(self, name: str) -> int:
        """机械停止 + 注销（原 stop_server body——重连/公开 stop 共用单源）。

        `session.close()` 兜底 `BaseException`（2026-10-13 用户实测缺陷）：退出
        路径上用户再按一次 Ctrl+C 会让它抛 `KeyboardInterrupt` ⇒ 若不兜底，
        **注销逻辑会被整体跳过**（server 残留在 `_servers`/`_tools`、工具仍注册、
        异常还冒泡到调用方）。清理是尽力而为 ⇒ 关闭失败/被中断**仍继续注销**。
        """
        session = self._clients.pop(name, None)
        self._owners.pop(name, None)          # 归属随连接一并清理（2026-10-13）
        if session:
            try:
                session.close()
            except BaseException:                                # noqa: BLE001
                pass

        count = self._registry.unregister_scope(f"mcp__{name}")
        with self._lock:
            self._lazy.pop(name, None)
            self._servers.pop(name, None)
            self._tools.pop(name, None)
            if self._has_baseline:
                self._record_change(name, "removed")
        return count

    def stop_all(self) -> None:
        """停止所有 MCP 服务器（会话关闭路径——停重连、免视图回填）。

        **中断安全**（2026-10-13 用户实测缺陷）：本方法是**进程退出路径**的收尾
        动作（CLI 的 Ctrl+C / EOF / `/quit`、服务面 `close()`）——用户此时再按
        一次 Ctrl+C 会在 `session.close()` 的 `future.result()` 等待处抛
        `KeyboardInterrupt` ⇒ 若不兜底，它会冒泡到调用方、退出时打印 traceback。
        清理是**尽力而为**语义 ⇒ 逐个 server 兜底 `BaseException`：一个 server
        被中断/失败**不影响其余 server 的清理**（子进程不留残留——M10 语义）。
        """
        self._closing = True
        self._reconnect_stop.set()
        for name in list(self._clients.keys()):
            try:
                self.stop_server(name)
            except BaseException:                                # noqa: BLE001
                pass        # 含 KeyboardInterrupt——退出路径不得冒泡（见 docstring）

    def restart(self, name: str, *,
                config: MCPServerConfig | None = None) -> list[MCPToolInfo]:
        """重启 MCP 服务器（2026-08-18——挂起/异常时手动恢复）。

        纯客户端进程控制（MCP 协议：客户端掌控服务器子进程——不依赖
        服务器配合）：stop_server（优雅终止 stdio 进程 + 注销工具）+
        start_server（重新启动 + 重新注册工具）——挂起/死锁可恢复。

        调用级取消仍不可控（第三方不处理 cancelled——调用有超时兜底
        _run_sync M11）——重启是进程级兜底手段。

        参数：
            name: 服务器名称（先 /mcp list 查看）
            config: 重启使用的配置（None = 沿用运行态 `_servers` 记录）；
                `sync_configs` 配置变更时注入归一后的**新**配置——
                start_server 仍走同一归一入口

        返回：
            重新发现的工具列表

        异常：
            ValueError: 服务器未运行/不存在
            RuntimeError: 启动失败（服务器保持已停止状态——不残留半态）
        """
        if config is None:
            config = self._servers.get(name)
        if config is None:
            raise ValueError(
                f"MCP server '{name}' 未运行/不存在（先 /mcp list 查看）")
        config = self._normalize_config(config)
        _scope = self._owners.get(name, "global")   # 重启**不改归属**（2026-10-13）
        self.stop_server(name)
        try:
            return self.start_server(config, scope=_scope)
        except Exception:
            # 重启失败——保持已停止状态（工具已注销——不残留半态——
            # 用户可再次 restart 或检查配置）
            raise

    # ---- 自动重连（2026-09-15 D2——连接态专项）----

    # 连接态消息特征（保守短表——SDK/子进程层——类型集之外的兜底）：
    # 末两项为 SDK 传输层对"链路已坏"的合成措辞（2026-09-15 实测：
    # HTTP 服务器被杀后，调用经 POST 非 2xx 合成 MCPError——无因果链可查，
    # 只能按措辞识别；stdio 断链则是 "Connection closed"）
    _CONN_PHRASES = ("connection closed", "connection lost", "broken pipe",
                     "stream closed", "connection reset", "server exited",
                     "process exited", "eof", "disconnected",
                     "server returned an error response", "session terminated")

    @staticmethod
    def _conn_exception_types() -> tuple:
        """连接态异常类型集（惰性构建——anyio/httpx2 导入容错）。"""
        global _CONN_TYPES_CACHE
        if _CONN_TYPES_CACHE:
            return _CONN_TYPES_CACHE
        types: tuple = (ConnectionError,)
        try:
            import anyio
            types += (anyio.ClosedResourceError, anyio.BrokenResourceError,
                      anyio.EndOfStream)
        except Exception:
            pass
        try:
            import httpx2
            types += (httpx2.ConnectError, httpx2.ReadError, httpx2.WriteError,
                      httpx2.RemoteProtocolError, httpx2.ConnectTimeout)
        except Exception:
            pass
        _CONN_TYPES_CACHE = types
        return types

    @staticmethod
    def _is_connection_error(exc: BaseException) -> bool:
        """连接态异常判定（保守——不确定 → 不自动）。

        遍历**因果链**（__cause__/__context__——SDK/包装层）：
        - 连接类（→ 触发重连）：ConnectionError 家族、anyio 资源关闭/流结束、
          httpx2 连接/读写/协议/连接超时异常，以及消息特征短表；
        - 非连接类（→ 不触发）：ToolError（业务错误——链中出现即否决）、
          调用超时（取消语义）、"未连接/已停止"（手动语义）、权限类。
        原则对齐 0.13 崩溃回收：只对**明确**分类触发，宁少勿滥。
        """
        from deeparche.core.errors import ToolError
        chain: list[BaseException] = []
        seen: set[int] = set()
        cur: BaseException | None = exc
        while cur is not None and id(cur) not in seen and len(chain) < 8:
            seen.add(id(cur))
            chain.append(cur)
            cur = cur.__cause__ or cur.__context__
        if any(isinstance(e, ToolError) for e in chain):
            return False
        types = MCPManager._conn_exception_types()
        for e in chain:
            text = str(e)
            if "工具调用超时" in text or "未连接" in text or "已停止" in text:
                continue
            if isinstance(e, types):
                return True
            low = text.lower()
            if any(p in low for p in MCPManager._CONN_PHRASES):
                return True
        return False

    def _schedule_reconnect(self, name: str, error: BaseException) -> None:
        """调度后台重连（去重——已有进行中则忽略；关闭/未运行不调度）。"""
        if not self._auto_reconnect or self._closing:
            return
        if name not in self._servers:
            return
        if self._reconnect_tokens.get(name) is not None:
            return  # 已有重连进行中
        token = object()
        self._reconnect_tokens[name] = token
        self._reconnect_state[name] = {"attempts": 0,
                                       "last_error": str(error),
                                       "next_at": 0.0}
        threading.Thread(target=self._reconnect_loop, args=(name, token),
                         name=f"mcp-reconnect-{name}", daemon=True).start()

    def _reconnect_loop(self, name: str, token: object) -> None:
        """后台重连循环：退避 → stop+start（同一原语）→ 成功回填+清状态。

        token 失效（手动 stop/restart/新 start）或关闭信号 → 立即退出
        （不"复活"已停止服务器）；配置快照在循环起点固定（避免重复读
        已被 stop 清空的 _servers）。
        """
        config = self._servers.get(name)
        if config is None:
            self._reconnect_tokens.pop(name, None)
            return
        # 重连复用 stop/start 机械原语（_stop_internal 会清 owner）——恢复
        # 归属账本，否则 sync_configs/aggregate 会误判该 server 为"新增"。
        scope = self._owners.get(name, "global")
        attempt = 0
        while not self._reconnect_stop.is_set():
            if self._reconnect_tokens.get(name) is not token:
                return
            delay = min(1.0 * (2 ** min(attempt, 16)),
                        self._reconnect_backoff_max)
            self._reconnect_state[name] = {
                "attempts": attempt + 1,
                "last_error": (self._reconnect_state.get(name)
                               or {}).get("last_error", ""),
                "next_at": time.time() + delay,
            }
            if self._reconnect_stop.wait(delay):
                return
            if self._reconnect_tokens.get(name) is not token:
                return
            try:
                self._stop_internal(name)
                self._start_internal(config)
                self._owners[name] = scope
            except Exception as exc:
                attempt += 1
                self._reconnect_state[name] = {
                    "attempts": attempt, "last_error": str(exc),
                    "next_at": 0.0}
                continue
            # 成功——清状态 + 视图回填（变更记录已在 start body 内记账）
            self._reconnect_tokens.pop(name, None)
            self._reconnect_state.pop(name, None)
            self._notify_tools_changed()
            return

    def reconnect_status(self, name: str) -> dict | None:
        """重连状态（None=无进行中重连；渲染单源取用）。"""
        with self._lock:
            st = self._reconnect_state.get(name)
            return dict(st) if st else None

    def list_servers(self) -> list[dict]:
        """列出所有 MCP 服务器状态。

        返回：
            服务器状态列表（reconnecting=重连中状态——None=正常）
        """
        result = []
        for name, config in self._servers.items():
            tools = self._tools.get(name, [])
            lazy_names = set((self._lazy.get(name) or {}).keys())
            result.append({
                "name": name,
                "command": config.command,
                "tools": len(tools),
                "lazy": len(lazy_names),
                "tool_names": [t.name for t in tools],
                "reconnecting": self.reconnect_status(name),
            })
        return result

    def _register_tool(self, server: str, session: _MCPSession,
                       tool: MCPToolInfo, *,
                       registry: ToolRegistry | None = None) -> None:
        """注册单个 MCP 工具（eager 与 lazy 激活**共用**——权限/审批/

        落盘完全同源；2026-09-15：单路径，故不提供 mcp_call 第二入口）。
        `registry` 显式目标用于 scope 替换/重绑定；None = 当前目标。
        """
        target = self._registry if registry is None else registry
        target.add(
            name=f"mcp__{server}__{tool.name}",
            description=tool.description,
            parameters=tool.parameters,
            fn=self._make_tool_fn(session, tool.name),
            scope=f"mcp__{server}",
            network_access=True,
        )

    def _ensure_lazy_tools(self, *, notify: bool = True,
                           registry: ToolRegistry | None = None) -> None:
        """注册 lazy 元工具（mcp_find——存在 lazy 服务器才注入；幂等）。

        `registry` 显式目标用于 hot reload 事务（在 work 副本上注册）；
        None = 当前目标注册表。
        """
        target = self._registry if registry is None else registry
        if target.has("mcp_find"):
            return
        manager = self

        def _find(query: str = "", server: str = "", top: int | None = None,
                  offset: int = 0, activate: bool = True) -> str:
            return manager._render_find(query, server, top, offset, activate)

        target.add(
            name="mcp_find",
            description=(
                "在大规模 MCP 服务器中检索工具（名称/描述匹配——工具过多时"
                "未直接暴露）。检索到后默认激活：下一次请求即可直接调用 "
                "mcp__{server}__{tool}；无匹配时换关键词或先用 mcp_list 看"
                "服务器名。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string",
                              "description": "检索关键词（空=列出全部待激活工具）"},
                    "server": {"type": "string",
                               "description": "限定服务器名（空=全部 lazy 服务器）"},
                    "activate": {"type": "boolean",
                                 "description": "是否激活命中工具（默认 true）"},
                    "top": {"type": "integer",
                            "description": "本页条数（缺省=配置页大小；0=全部一页）"},
                    "offset": {"type": "integer", "description": "起始序号"},
                },
            },
            fn=_find,
            scope="builtin",
        )
        # 首次注入 mcp_find = 拓扑变化（新工具进 master）——回填视图
        if notify:
            self._notify_tools_changed()

    def _render_find(self, query: str, server: str, top, offset: int,
                     activate: bool) -> str:
        """mcp_find 渲染：检索 lazy 工具（可选激活）+ 分页 + 续查页脚。"""
        matches: list[tuple[str, MCPToolInfo]] = []
        terms = [t for t in (query or "").lower().replace(",", " ").split()
                 if t]
        with self._lock:
            for srv, tools in self._lazy.items():
                if server and srv != server:
                    continue
                for tname, info in sorted(tools.items()):
                    hay = f"{tname} {info.description or ''}".lower()
                    if not terms or any(t in hay for t in terms):
                        matches.append((srv, info))
        if not matches:
            return ("没有匹配的待激活工具（可换关键词，或用 mcp_list 查看"
                    "服务器与工具总数）。")
        page_size = int(top) if top is not None else int(
            getattr(self._lim, "mcp_list_page_size", 0) or 0)
        page, total, off = paginate(matches, top=page_size,
                                    offset=int(offset or 0))
        activated = []
        if activate and page:
            for srv, info in page:
                self.activate(srv, [info.name])
                activated.append(f"mcp__{srv}__{info.name}")
        items = [f"- {srv}/{info.name}: {info.description or '(无描述)'}"
                 for srv, info in page]
        out = render_page(
            items, total=total, offset=off, unit="个",
            budget=int(getattr(self._lim, "result_budget", 0) or 0),
            continue_hint=(f"mcp_find(query={query!r}, server={server!r}, "
                           f"offset={{offset}}, top={page_size})"))
        if activated:
            # 激活说明在分页文本**之外**（不占本页计数——2026-09-15）
            out += (f"\n（已激活 {len(activated)} 个——下轮可直接调用："
                    f"{', '.join(activated[:5])}"
                    f"{' 等' if len(activated) > 5 else ''}）")
        return out

    def activate(self, server: str, names: list[str]) -> list[str]:
        """激活 lazy 工具（注册为独立 ToolDef——与 eager 同一注册路径）。

        Returns:
            实际激活的 prefixed 工具名列表
        """
        cfg = self._servers.get(server)
        session = self._clients.get(server)
        if cfg is None or session is None:
            return []
        done: list[str] = []
        with self._lock:
            pool = self._lazy.get(server) or {}
            for name in names:
                info = pool.pop(name, None)
                if info is None:
                    continue
                self._register_tool(server, session, info)
                done.append(f"mcp__{server}__{name}")
        if done:
            self._notify_tools_changed()
        return done

    def _make_tool_fn(self, session: _MCPSession, tool_name: str):
        """创建工具调用函数（闭包捕获 session 和 tool_name）。

        2026-09-15（D2）：调用异常先过连接态分类——明确连接态 → 后台
        重连（本调用照常报错——调用方语义不变）；其余原样上抛。

        参数：
            session: MCP 会话
            tool_name: 工具名称

        返回：
            工具调用函数
        """
        def tool_fn(**kwargs: Any) -> str:
            try:
                text = session.call_tool(tool_name, kwargs)
            except Exception as exc:
                if self._is_connection_error(exc):
                    self._schedule_reconnect(session.config.name, exc)
                raise
            # 2026-09-13（工具默认与信息可见性）：超预算 → 统一落盘
            # （第三方工具结果不再只能被内核截断丢弃）
            return store_preview(text, f"mcp-{session.config.name}",
                                 self._dump_dir, self._lim.result_budget)
        tool_fn.__name__ = f"mcp_{session.config.name}_{tool_name}"
        return tool_fn


class MCPConfigTransaction:
    """hot_reload MCP 配置事务（prepare → stage → commit / abort）。

    设计目标（P4 2026-12-02）：热重载 MCP 源**不许半态**。普通
    `aggregate_configs` 保留 partial 诊断语义（逐项结果/失败可见），但热重载
    必须"全部成功才停旧/切 owner/发布"：

    - `prepare`：目标 server 配置 + 旧 owner/client 快照（构造时）；
    - `stage`：新连接启动并发现工具，但**不发布**（不写 `_clients`/注册表）；
    - `commit`：先在目标（work）注册表完成全部工具注册（失败即中止，旧面
      不受影响），随后停止被替换/移除的旧会话并发布新 owner/client；
    - `abort`：关闭 staged 连接；运行态/注册表原样保留。

    事务只由 `MCPManager.prepare_reconcile_configs` 创建；`commit` 的
    `registry` 必须是 hot reload 的 work 副本——原注册表由 HotReloadManager
    在成功后一次 `restore` 接管。
    """

    def __init__(self, manager: "MCPManager",
                 desired: dict[str, tuple[MCPServerConfig, str]], *,
                 parallel: bool = True) -> None:
        self._manager = manager
        self._desired = dict(desired)
        self._parallel = bool(parallel)
        self._staged: dict[str, tuple[Any, list[MCPToolInfo]]] = {}
        self._staged_done = False
        self._committed = False
        self._aborted = False
        # prepare：旧 owner/client 快照（诊断/回退语义的依据；事务在 commit
        # 前从不写这些 dict）。
        self._snapshot = {
            "servers": dict(manager._servers),
            "clients": dict(manager._clients),
            "tools": dict(manager._tools),
            "owners": dict(manager._owners),
            "lazy": {k: dict(v) for k, v in manager._lazy.items()},
        }

    @property
    def snapshot(self) -> dict[str, Any]:
        """prepare 时的旧运行态快照（只读诊断）。"""
        return self._snapshot

    def _reuse(self, name: str, config: MCPServerConfig) -> bool:
        """配置相同且会话存在 ⇒ 复用连接（owner 只是账本，可随事务转移）。"""
        manager = self._manager
        return (name in manager._clients
                and manager._servers.get(name) == config)

    def stage(self) -> None:
        """启动所有新增/变更 server 的连接（**不发布**）。"""
        if self._staged_done:
            return
        manager = self._manager
        to_stage = [(name, config)
                    for name, (config, _scope) in self._desired.items()
                    if not self._reuse(name, config)]
        errors: list[str] = []

        def _one(name: str, config: MCPServerConfig):
            session, tools = manager._stage_session(config)
            return name, session, tools

        if self._parallel and len(to_stage) > 1:
            with ThreadPoolExecutor(
                    max_workers=min(len(to_stage), 8),
                    thread_name_prefix="mcp-stage") as pool:
                futures = {
                    pool.submit(_one, name, config): name
                    for name, config in to_stage}
                for future in as_completed(futures):
                    name = futures[future]
                    try:
                        _name, session, tools = future.result()
                    except BaseException as exc:                 # noqa: BLE001
                        if not isinstance(exc, Exception):
                            self.abort()
                            raise
                        errors.append(
                            f"{name}: {type(exc).__name__}: {exc}")
                    else:
                        self._staged[_name] = (session, tools)
        else:
            for name, config in to_stage:
                try:
                    _name, session, tools = _one(name, config)
                except BaseException as exc:                     # noqa: BLE001
                    if not isinstance(exc, Exception):
                        self.abort()
                        raise
                    errors.append(f"{name}: {type(exc).__name__}: {exc}")
                else:
                    self._staged[_name] = (session, tools)
        if errors:
            self.abort()
            raise RuntimeError("MCP 事务 stage 失败：" + "；".join(errors))
        self._staged_done = True

    def commit(self, registry: ToolRegistry) -> list[tuple[str, bool, str]]:
        """原子发布：全部工具先注册到 work，再停旧/切 owner/发布运行态。"""
        if self._committed:
            raise RuntimeError("MCP 事务已提交（不可重复 commit）")
        if not self._staged_done:
            self.stage()
        manager = self._manager
        final: dict[str, tuple[MCPServerConfig, str, Any,
                               list[MCPToolInfo], dict[str, MCPToolInfo]]] = {}
        threshold = manager._lazy_threshold()
        for name, (config, scope) in self._desired.items():
            if name in self._staged:
                session, tools = self._staged[name]
            else:
                session = manager._clients.get(name)
                if session is None:
                    raise RuntimeError(
                        f"MCP 事务提交失败：{name} 无可用会话")
                tools = manager._tools.get(name, [])
            lazy_map = ({t.name: t for t in tools}
                        if threshold > 0 and len(tools) > threshold else {})
            final[name] = (config, scope, session, tools, lazy_map)

        # ① 提交屏障：在 work 注册表完成全部注册；失败 ⇒ 旧运行态/旧面不变。
        #    先清掉 work 上不属于本次目标的所有 mcp scope（移除/切换 server
        #    的工具不得跟随 restore 残留）。
        keep_scopes = {f"mcp__{name}" for name in final}
        for tool_name in list(registry.names):
            tool = registry.get(tool_name)
            scope = str(getattr(tool, "scope", "") or "")
            if scope.startswith("mcp__") and scope not in keep_scopes:
                registry.unregister_scope(scope)
        for name, (_config, _scope, session, tools,
                   lazy_map) in final.items():
            if lazy_map:
                registry.unregister_scope(f"mcp__{name}")
                continue

            def _register_all(target: ToolRegistry, *,
                              _name: str = name,
                              _session: Any = session,
                              _tools: list[MCPToolInfo] = tools) -> None:
                for tool in _tools:
                    manager._register_tool(
                        _name, _session, tool, registry=target)

            registry.replace_scope(f"mcp__{name}", _register_all)
        if any(item[4] for item in final.values()):
            manager._ensure_lazy_tools(registry=registry, notify=False)

        # ② 全部注册成功后才停止旧会话（替换/移除；复用连接不动）。
        stale = (set(manager._clients) | set(manager._servers)
                 | set(manager._owners) | set(manager._tools)
                 | set(manager._lazy))
        for name in sorted(stale):
            if name not in final or name in self._staged:
                manager._discard_running(name, record=True)

        # ③ 发布新运行态（dict 级操作；不再有可失败的注册动作）。
        for name, (config, scope, session, tools,
                   lazy_map) in final.items():
            manager._servers[name] = config
            manager._clients[name] = session
            manager._tools[name] = tools
            manager._owners[name] = scope
            if lazy_map:
                manager._lazy[name] = lazy_map
            else:
                manager._lazy.pop(name, None)
            if name in self._staged:
                manager._record_change(name, "added")
        manager._has_baseline = True
        self._committed = True
        return [(name, True, "") for name in final]

    def abort(self) -> None:
        """关闭 staged 连接；运行态/注册表不变（幂等）。"""
        if self._committed or self._aborted:
            return
        self._aborted = True
        for session, _tools in self._staged.values():
            try:
                session.close()
            except BaseException:                                # noqa: BLE001
                pass
        self._staged.clear()
        self._staged_done = True


# ============================================================
# register_mcp_tools —— MCP 能力注册（2026-08-25 分离注册重建）
# ============================================================

def _mcp_command_grammar():
    """`/mcp` 的唯一声明式 grammar（直接 handler / 命令分发共用）。"""
    from deeparche.core.command_grammar import A, G
    return G(subs={
        "list": G(),
        "restart": G(positionals=(A("mcp_servers", name="server",
                                     required=True),)),
    }, label_source="mcp_args")


def register_mcp_tools(registry: ToolRegistry, manager: Any) -> None:
    """注册 mcp 管理工具族 + /mcp 命令（合一注册——双通道分离）。

    2026-08-25（分离注册重建——取代 mcp_cmd 字符串分发混合工具）：
    - **工具（模型通道——审批链）**：mcp_list（只读——自愈前查询）+
      mcp_restart（medium——重启挂起/异常服务器）——参数化（模型经 schema
      传参——不再记字符串协议）
    - **命令（用户通道——免审批）**：/mcp——薄封装 _cmd_dispatch（字符串
      协议 list/restart <名称>——用户输入自然形态）——两条通道共享底层
      （manager.list_servers/restart——显式选择）

    Args:
        registry: 目标工具注册表
        manager: MCPManager 实例（duck-typing——不 import 具体类）
    """
    registry.add(
        name="mcp_list",
        description=(
            "查看已连接的 MCP 服务器与工具规模（服务器/工具名属运行时数据，"
            "经调用返回）。用途：确认连接状态；挂起/异常时用 mcp_restart "
            "恢复；工具很多时用 mcp_find 按关键词检索。可用 server 参数查看"
            "某服务器工具清单（分页）。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "server": {"type": "string",
                           "description": "服务器名（缺省=只列服务器概览）"},
                "top": {"type": "integer",
                        "description": "本页条数（缺省=配置页大小；0=全部一页）"},
                "offset": {"type": "integer", "description": "起始序号"},
            },
        },
        fn=lambda server="", top=None, offset=0: _render_mcp_servers(
            manager, server=server, top=top, offset=offset),
        scope="builtin",
        read_only=True,
    )
    registry.add(
        name="mcp_changes",
        description=(
            "查看 MCP 最近的变更记录（服务器增删/工具集变化——按名称聚合、"
            "最近优先）。收到「MCP 已更新」提示或不确定服务器/工具是否可用"
            "时查看。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "limit": {"type": "integer",
                          "description": "本页条数（缺省=配置上限；0=全部一页）"},
                "offset": {"type": "integer", "description": "起始序号"},
            },
        },
        fn=lambda limit=None, offset=0: _render_mcp_changes(
            manager, limit, offset),
        scope="builtin",
        read_only=True,
    )
    registry.add(
        name="mcp_restart",
        description=(
            "重启指定 MCP 服务器（挂起/异常时手动恢复——先 mcp_list 查看"
            "服务器名）。重启后工具重新发现注册。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": "服务器名称（先 mcp_list 查看）",
                },
            },
            "required": ["name"],
        },
        fn=lambda name: _do_mcp_restart(manager, name),
        scope="builtin",
        risk_level="medium",
    )

    def _cmd_mcp(ctx: Any, arg: str) -> CommandResult:
        """/mcp [list|restart <名称>] —— 查看/重启 MCP 服务器（用户入口）。"""
        from deeparche.core.command_grammar import parse
        grammar = _mcp_command_grammar()
        parsed = getattr(ctx, "parsed_args", None)
        if parsed is None:
            parsed = parse(grammar, f"/mcp {arg or ''}".strip())
        if parsed.errors:
            for issue in parsed.errors:
                ctx.emit(f"  {issue.message}", "err")
            return CommandResult.user_error("invalid_arguments", "")
        sub = parsed.subcommands[0] if parsed.subcommands else "list"
        if sub == "restart":
            name = parsed.positionals[0]
            try:
                tools = manager.restart(name)
            except Exception as exc:  # noqa: BLE001 —— 用户可见失败
                ctx.emit(f"  重启失败: {exc}", "err")
                return CommandResult.user_error("restart_failed", str(exc))
            text = (f"已重启 {name}: {len(tools)} 个工具"
                    f"（{', '.join(t.name for t in tools[:5])}"
                    f"{'...' if len(tools) > 5 else ''}）")
        else:
            text = _render_mcp_servers(manager)
        for line in text.splitlines():
            ctx.emit(f"  {line}", "info")
        return CommandResult.ok_result()

    registry.add_command(CommandDef(
        "/mcp",
        "查看/重启 MCP 服务器（list|restart <名称>）",
        _cmd_mcp,
        grammar=_mcp_command_grammar(),
    ))


def _page_size(manager: Any) -> int:
    """默认页大小（0=不限——P0 默认开放）。"""
    return int(getattr(getattr(manager, "_lim", None),
                       "mcp_list_page_size", 0) or 0)


def _budget(manager: Any) -> int:
    return int(getattr(getattr(manager, "_lim", None),
                       "result_budget", 0) or 0)


def _render_mcp_servers(manager: Any, *, server: str = "",
                        top: int | None = None, offset: int = 0) -> str:
    """渲染服务器/工具清单（分页——mcp_list 工具与 /mcp 命令共享单源）。"""
    if top is None:
        top = _page_size(manager)
    servers = manager.list_servers()
    if not servers:
        return "无 MCP 服务器连接"
    if server:
        target = next((s for s in servers if s["name"] == server), None)
        if target is None:
            names = ", ".join(s["name"] for s in servers)
            return f"未找到服务器 {server!r}。已连接: {names}"
        names = sorted(target.get("tool_names") or [])
        page, total, off = paginate(names, top=int(top or 0),
                                    offset=int(offset or 0))
        items = [f"- {n}" for n in page]
        return render_page(
            items, total=total, offset=off, unit="个工具",
            budget=_budget(manager),
            continue_hint=(f"mcp_list(server={server!r}, "
                           f"offset={{offset}}, top={int(top or 0)})"))
    page, total, off = paginate(servers, top=int(top or 0),
                                offset=int(offset or 0))
    items = []
    for s in page:
        _lazy = int(s.get("lazy") or 0)
        _extra = f"（{_lazy} 个未激活——用 mcp_find 检索）" if _lazy else ""
        _rc = s.get("reconnecting")
        if _rc:
            _err = str(_rc.get("last_error") or "未知").replace("\n", " ")[:60]
            _extra += (f"（重连中：第 {_rc.get('attempts', 1)} 次；"
                       f"上次错误：{_err}）")
        items.append(f"- {s['name']}: {s['tools']} 个工具{_extra}")
    return render_page(
        items, total=total, offset=off, unit="个服务器",
        budget=_budget(manager),
        continue_hint=(f"mcp_list(offset={{offset}}, "
                       f"top={int(top or 0)})"))


def _render_mcp_changes(manager: Any, limit: int | None = None,
                        offset: int = 0) -> str:
    """渲染 MCP 变更记录（聚合表——最近优先；分页）。"""
    total = manager.changes_total()
    if total == 0:
        return "（暂无 MCP 变更记录——本次会话内服务器未发生过增删改）"
    if limit is None:
        limit = int(getattr(getattr(manager, "_lim", None),
                            "change_log_max", 0) or 0)
    entries = manager.changes(limit=int(limit or 0), offset=int(offset or 0))
    items = []
    for e in entries:
        ts = time.strftime("%H:%M:%S", time.localtime(e.get("at") or 0))
        suffix = f" ×{e['count']}" if int(e.get("count") or 1) > 1 else ""
        items.append(f"- [{ts}] {e.get('action')}: {e.get('name')}{suffix}")
    return render_page(
        items, total=total, offset=max(0, int(offset or 0)), unit="条",
        budget=_budget(manager),
        continue_hint=f"mcp_changes(offset={{offset}}, limit={int(limit or 0)})")


def _do_mcp_restart(manager: Any, name: str) -> str:
    """重启指定服务器（mcp_restart 工具 fn）。"""
    name = (name or "").strip()
    if not name:
        return "错误: 服务器名称为空（先 mcp_list 查看）"
    try:
        tools = manager.restart(name)
        return (f"已重启 {name}: {len(tools)} 个工具"
                f"（{', '.join(t.name for t in tools[:5])}"
                f"{'...' if len(tools) > 5 else ''}）")
    except Exception as exc:
        return f"重启失败: {exc}"
