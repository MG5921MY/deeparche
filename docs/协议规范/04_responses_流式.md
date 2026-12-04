# 协议规范 04：OpenAI Responses — 流式

> 依据：openai SDK 2.44.0 `types/responses/response_stream_event.py` + 2026-08-02 HTTP 层原始 SSE（raw_docs/03/04）
> 重点：**终态有两个（completed / incomplete）——都带 usage**（本项目踩坑记录）

## 1. 流式请求

与 03 相同，`stream: true`。**无 include_usage 参数**（Responses 协议 usage 随终态事件返回）。

## 2. 响应：SSE 事件序列

每事件 `{"type": "...", ...}`，关键事件：

| 事件类型 | 作用 | 是否带 usage |
|---|---|---|
| `response.created` / `response.in_progress` | 生命周期开始 | 否 |
| `response.reasoning_text.delta` / `.done` | 推理文本增量/完成 | 否 |
| `response.output_text.delta` / `.done` | 输出文本增量/完成 | 否 |
| `response.content_part.done` | 内容块完成 | 否 |
| `response.output_item.done` | 输出项完成（message/function_call） | 否 |
| **`response.completed`** | **正常终态** | ✅ `response.usage` |
| **`response.incomplete`** | **截断/过滤终态** | ✅ `response.usage` |
| `response.failed` | 错误终态 | 错误处理（SDK 抛异常） |

### 终态事件结构

```
{"type": "response.completed" | "response.incomplete",
 "response": {
   id, status, model, output: [...],   // 完整响应对象
   incomplete_details: {"reason": "max_output_tokens" | "content_filter"} | null,
   usage: ResponseUsage,               // ← usage 唯一携带点
   ...
 },
 "sequence_number": int}
```

## 3. ⚠️ 双终态约束（实测铁证，本项目踩坑）

| 终态 | 触发条件 | usage |
|---|---|---|
| `response.completed` | 正常完成 | ✅ 完整 |
| `response.incomplete` | **max_output_tokens 截断** / content_filter | ✅ **完整**（实测 DeepSeek/MiMo 都返回） |

**约束（实现必须满足）**：`completed` 与 `incomplete` **都要处理**并提取 `response.usage`——只处理 completed 会让所有截断请求（常见于 max_tokens 受限测试/长输出）usage 丢失（历史 bug D，已修复）。

**误导链警示**：用小的 max_output_tokens 探测时所有请求都截断 → 终态恒为 incomplete → 若只处理 completed 会误判"端点不返回 usage"（本项目真实发生过）。

**额外约束**：openai SDK 2.x 中终态事件的 usage 嵌套在 `event.response.usage`（不是 `event.usage`）——兼容两种形态（部分兼容端点直接放 `event.usage`）。

## 4. usage 字段

与 03 相同（`ResponseUsage`：input/output/total + input_tokens_details.cached_tokens + output_tokens_details.reasoning_tokens，5 字段必填）。

## 5. 实测样例（2026-08-02，截断请求）

```json
// DeepSeek response.incomplete（reason=max_output_tokens）
{"type":"response.incomplete","response":{...,"incomplete_details":{"reason":"max_output_tokens"},
 "usage":{"input_tokens":96,"input_tokens_details":{"cached_tokens":0},
  "output_tokens":32,"output_tokens_details":{"reasoning_tokens":7},"total_tokens":128}}}

// MiMo response.incomplete（usage 完整）
{"type":"response.incomplete","response":{...,"incomplete_details":{"reason":"max_output_tokens"},
 "usage":{"input_tokens":24,"input_tokens_details":{},
  "output_tokens":32,"output_tokens_details":{"reasoning_tokens":12},"total_tokens":56}}}
```

## 6. 本项目处理（计算点）

- `llm/adapter.py::_stream_responses`：completed + incomplete 双终态 → `parse_responses_usage`
- 事件流：output_text.delta → text；reasoning_text.delta → reasoning；output_item.done(function_call) → tool_call_done；终态 → done(usage)
- usage 缺失（网络中断等）→ `_finalize_usage` 估算（estimated 标注）
