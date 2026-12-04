# 协议规范 07：MCP（Model Context Protocol）— 2026-07-28 规范 + 官方 SDK v2

> 依据：modelcontextprotocol.io 官方文档 + py.sdk.modelcontextprotocol.io llms-full.txt（v2 全文档）+ 本项目真实连接验证（playwright-mcp）

## 1. 协议概览

MCP 让应用以标准化方式为 LLM 提供上下文（工具/资源/提示），分离"提供上下文"与"LLM 交互"。

**两个协议时代**（Client 自动协商）：

| 时代 | 版本 | 连接方式 | 会话 |
|---|---|---|---|
| 握手时代 | ≤ 2025-11-25 | `initialize` 握手（客户端提议版本→服务器还价→确认） | 有会话（stdio 流 / HTTP Mcp-Session-Id） |
| 现代 | 2026-07-28 | `server/discover` 单次探测 | **无会话**（每请求 `_meta` 携带协议版本/clientInfo/capabilities；Streamable HTTP 无 Session-Id——负载均衡友好） |

**v2 SDK（mcp 2.0.0）Client 兼容两代**：`mode="auto"`（默认）先探测 discover，老服务器报错自动回退 initialize 握手——一个 Client 连两代服务器，零分支代码。

## 2. 消息格式（JSON-RPC 2.0）

- Request：`{jsonrpc:"2.0", id, method, params?}`——id 会话内不得复用
- Response：`{jsonrpc:"2.0", id, result? | error?}`——result 与 error 二选一；error 含整数 code + message
- Notification：`{jsonrpc:"2.0", method, params?}`——无 id，不回复
- `_meta` 保留元数据；错误码：-32602 参数/未知工具、-32603 内部、-32002 资源未找到、-32020~-32022 新规范保留（header/能力/版本）

## 3. 传输层

| 传输 | 细节 |
|---|---|
| **stdio** | 子进程 stdin/stdout；消息换行分隔（不内嵌换行）；stderr 可写日志；Windows 命令归一（.cmd/.bat/.exe/.ps1）官方处理；进程树 Job Object 管理 |
| **Streamable HTTP** | 单端点 POST+GET；POST 请求/通知→202；请求类→SSE 或 JSON；GET 开 SSE 流；握手时代用 Mcp-Session-Id（无→400，失效→404 需重初始化）；现代时代无会话 |

## 4. 服务器能力

| 能力 | 方法 | 要点 |
|---|---|---|
| **Tools** | `tools/list` / `tools/call` | `{name, title?, description, inputSchema, outputSchema?, annotations?}`；结果 `content`（text/image/audio/resource_link）+ `structuredContent` + `isError`；工具错误=isError:true 的结果（协议错误=JSON-RPC error） |
| **Resources** | `resources/list` / `read` / `templates/list` | `{uri, name, mimeType?, size?}`；uriTemplate（RFC 6570）；错误 -32002 |
| **Prompts** | `prompts/list` / `get` | `{name, description?, arguments:[{name, required?}]}`；返回 messages 数组 |

**2026-07-28 变更**：结构化工具输出 `structuredContent`；elicitation（服务器向用户请求信息）；工具结果支持 resource links；`Mcp-Method`/`Mcp-Name` 头（网关路由）；结果缓存提示（ttlMs/cacheScope）；扩展机制（reverse-DNS 能力包）。

**已废弃（2026-07-28，SEP-2577）**：roots、服务器发起 sampling、协议 logging（`MCPDeprecationWarning`）；`ping` 移除；progress 仅服务器→客户端。

## 5. 官方 SDK（mcp 2.0.0）

- **Client 一等对象**：`Client(stdio_client(StdioServerParameters), mode="auto")`——`async with` 自动连接+协商
- `client.list_tools()` → ListToolsResult（`result.tools`，`tool.input_schema` snake_case）
- `client.call_tool(name, args)` → CallToolResult（`result.content`/`result.is_error`）
- `client.server_info`/`client.protocol_version`/`client.server_capabilities`
- 字段 snake_case（v1 camelCase 已改）；`mcp-types` 独立包（wire 类型）
- **v1.x 维护线**：`mcp>=1.28,<2`（安全补丁继续；不采用——用最新 v2）
- **HTTP 传输**：`streamable_http_client(url, http_client=..., terminate_on_close=True)`；
  客户端经官方工厂 `create_mcp_http_client(headers=...)`（MCP 推荐超时）；
  **传入自有 client 时 SDK 不托管其生命周期**（client_provided 分支——调用方关闭）

## 6. 本项目处理（计算点）

- `builtin/mcp.py`：`_MCPSession`（专用事件循环线程 + `Client(传输, mode="auto")`
  常驻连接；同步桥 `run_coroutine_threadsafe`）；`MCPManager` 生命周期/注册
  （`mcp__{server}__{tool}` 命名）
- 工具结果：`is_error` → "Error: ..."；文本块拼接
- 已删除：自研 JSON-RPC（v1 手工实现）与 `_resolve_command`（官方 get_windows_executable_command 覆盖）

## 7. 实测（2026-08-02）

- playwright-mcp（2025 时代服务器）经 mode="auto" 回退握手连接成功：21 工具发现 + browser_snapshot 真实调用 ✓

## 8. 本项目连接态（2026-09-15——远程传输 + 自动重连）

**传输矩阵**（`[[mcp.servers]]`——单源校验 `orch/bootstrap.py:build_mcp_server_config`）：

| 配置 | 传输 | 说明 |
|---|---|---|
| `command = [...]` | stdio | 本地子进程（现状不变） |
| `url = "https://..."` | Streamable HTTP | 远程端点；`headers = { Authorization = "Bearer ${ENV}" }`——`${ENV}` 在**启动点**插值（复用 providers 插值单源；缺失变量显式报错、错误信息不含值） |

二者**互斥且必居其一**（同时写/都缺 → 启动失败记 `mcp_results`，不阻断装配）。

**自动重连**（`[mcp] auto_reconnect = true` 默认开；`reconnect_backoff_max = 60` 秒）：

- 触发：tools/call 遇**明确连接态**异常（传输断开/进程退出类——类型集 + 消息特征短表）；
  ToolError（业务错误）/调用超时/未连接/手动停止**不触发**（保守分类——不确定不自动）
- 执行：后台线程指数退避（1×2^n 封顶）→ `stop_server`+`start_server`（**同一原语**）——
  成功清状态 + 视图回填 + 变更记录（A5）；失败继续退避（默认无限，退避封顶）
- 手动操作优先：stop/restart/新 start 作废进行中的重连（token——不"复活"已停止服务器）
- 可见：`mcp_list` / `/mcp list` 显示"重连中：第 N 次；上次错误：…"
