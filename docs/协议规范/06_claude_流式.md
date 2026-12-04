# 协议规范 06：Anthropic Messages（claude）— 流式

> 依据：anthropic SDK 0.120.2 `types/raw_message_start_event.py` / `raw_message_delta_event.py` / `message_delta_usage.py` + 2026-08-02 HTTP 层原始 SSE（raw_docs/05/06）
> 重点：**message_delta 的 usage 是 cumulative 累计值**（本项目踩坑记录）

## 1. 流式请求

与 05 相同，`stream: true`。

## 2. 响应：SSE 事件序列（Anthropic 标准流式）

| 事件类型 | 作用 | 是否带 usage |
|---|---|---|
| `message_start` | 流开始，`message: Message`（含 usage 基线） | ✅ `message.usage`（完整 Usage 类型） |
| `content_block_start` | 内容块开始（text/tool_use/thinking） | 否 |
| `content_block_delta` | 内容增量（text_delta/thinking_delta/input_json_delta） | 否 |
| `content_block_stop` | 内容块结束 | 否 |
| `message_delta` | 流结束前累计汇总，`usage: MessageDeltaUsage` | ✅（**cumulative 累计值**） |
| `message_stop` | 流结束 | 否 |

## 3. ⚠️ 两个 usage 事件的结构差异（官方 SDK 证据）

### `message_start` → 完整 `Usage`（9 字段，同非流式）

基线值：`input_tokens` / `cache_read_input_tokens` / `cache_creation_input_tokens`（input 侧一次给全）。

### `message_delta` → `MessageDeltaUsage`（6 字段子集，**全部 cumulative 累计值**）

| 字段 | 类型 | 干什么 | 作用 | 约束/备注 |
|---|---|---|---|---|
| `output_tokens` | int（必填） | **累计**输出 token（流到此为止的总额） | 权威输出值 | **每次 delta 都是累计值**——多次 delta 取**最后一次**，不可累加 |
| `input_tokens` | int\|null | 累计输入（与基线一致） | 冗余 | 与 message_start 相同 |
| `cache_read_input_tokens` | int\|null | 累计缓存读取 | 与基线一致 | 冗余 |
| `cache_creation_input_tokens` | int\|null | 累计缓存创建 | 与基线一致 | 冗余 |
| `output_tokens_details` | object\|null | 输出明细（thinking_tokens） | 推理明细 | 同非流式结构 |
| `server_tool_use` | object\|null | 服务端工具 | 未用 | — |

**约束（实现必须满足）**：`output_tokens` 是**累计值**——**赋值取最终值**（`=` 而非 `+=`）。多 delta 端点（官方 Anthropic）下 `+=` 会重复累加翻倍（历史 bug A，已修复；MiMo 端点单 delta 恰好掩盖）。

## 4. 实测样例（2026-08-02）

```json
// MiMo message_start（基线）
{"type":"message_start","message":{...,"usage":{"input_tokens":62,"output_tokens":0,
 "cache_read_input_tokens":192}}}
// MiMo message_delta（最终累计）
{"type":"message_delta","usage":{"input_tokens":62,"output_tokens":32,
 "cache_read_input_tokens":192},"stop_reason":"max_tokens"}

// DeepSeek 同构（cache=0）
{"type":"message_start","message":{...,"usage":{"input_tokens":90,"output_tokens":0,
 "cache_read_input_tokens":0,"cache_creation_input_tokens":0}}}
{"type":"message_delta","usage":{"input_tokens":90,"output_tokens":32,
 "cache_read_input_tokens":0,"cache_creation_input_tokens":0},"stop_reason":"end_turn"}
```

### ⚠️ 2026-08-17 新实测（mimo 端点行为变化——此前记录已陈旧）

mimo 端点（api.xiaomimimo.com /anthropic）**流式 message_start 的
input 侧现返回 0**——真实 input/cache 只在 message_delta 返回：

```json
// MiMo message_start（2026-08-17 直连 SDK 实测）
{"message":{...,"usage":{"input_tokens":0,"output_tokens":0,
 "cache_read_input_tokens":null,"cache_creation_input_tokens":null}}}
// MiMo message_delta（2026-08-17 直连 SDK 实测——真实值在这里）
{"message_delta","usage":{"input_tokens":57,"output_tokens":216,
 "cache_read_input_tokens":192,...}}
```

对照：同请求非流式 `usage = {input:249, cache_read:192}`（57+192=249
一致）——delta 的 input 即真实总输入。**DeepSeek 端点无此问题**
（message_start 正常返回基线）。处理：message_delta 补收 input 侧
（delta 有非零值则覆盖基线——官方端点 delta 与 start 一致，覆盖无害）。

## 5. 本项目处理（计算点）

- `llm/adapter.py::_stream_claude`：
  - message_start：`input_tokens` / `cache_read`（`or 0` 防 null）
  - message_delta：`output_tokens = 值`（**赋值**）；`thinking_tokens` → reasoning；
    **input 侧补收**（2026-08-17——delta 非零则覆盖基线——mimo 端点真实值）
  - message_stop：done(usage)
- 推理（thinking）内容：`thinking_delta` 累积 → reasoning 事件
- 工具调用：`input_json_delta` 按 pending 累积 → content_block_stop 时完整
