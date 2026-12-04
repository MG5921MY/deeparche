# 协议规范 02：OpenAI Chat Completions（compatible）— 流式

> 依据：openai SDK（历史快照 2.44.0 chat chunk schema）+ 2026-08-02 HTTP 层原始 SSE（raw_docs/01/02）
> **2026-09-18 注**：实现以 `llm/adapter.py::_stream_compatible` 为准；SDK 版本号仅历史依据。
> 重点：**usage 在流式字节流中的位置随端点实现而变**——本项目踩坑记录（DeepSeek finish_reason 块）
>
> **阅读须知**：§3「任意块有 usage 即收」为 **硬约束**，后续改动流式解析不得回退为「只收空 choices 尾块」。

## 1. 流式请求

与 01 相同，区别：
- `stream: true`
- `stream_options: {"include_usage": true}`（请求 usage；**注意 DeepSeek 对该参数的行为特殊**——见 §3）

## 2. 响应：SSE 块序列

每块为 `ChatCompletionChunk`（`data: {...}` 行，结尾 `data: [DONE]`）：

| 块类型 | choices | 内容 | 出现时机 |
|---|---|---|---|
| 内容块 | 非空 | `delta.content` / `delta.reasoning_content` / `delta.tool_calls` | 生成中，多个 |
| 完成块 | 非空（`finish_reason` 非 null） | delta 收尾 | 最后内容块；**DeepSeek 在此块携带 usage** |
| 尾块 | **空数组** | 仅 usage | OpenAI 标准（include_usage）；**MiMo 实测此形态** |
| `[DONE]` | — | 流结束标记 | 末尾 |

### chunk 顶层字段

| 字段 | 类型 | 作用 | 约束/备注 |
|---|---|---|---|
| `id` | string | 请求 ID | 每块相同 |
| `object` | "chat.completion.chunk" | 类型标记 | — |
| `model` | string | 模型名 | — |
| `choices` | array | 增量输出（delta） | 尾块为空数组 |
| `usage` | CompletionUsage\|null | **整请求累计用量** | 仅出现在末块；**null 为常态（中间块恒 null）** |

### delta 字段（choices[0].delta）

| 字段 | 类型 | 干什么 | 作用 | 备注 |
|---|---|---|---|---|
| `content` | string\|null | 文本增量 | 累积拼接 = 最终输出 | 空字符串可能（完成块收尾） |
| `reasoning_content` | string\|null | 推理文本增量（兼容端点字段） | 累积 = 推理内容 | MiMo/DeepSeek 有；OpenAI 无此字段 |
| `tool_calls` | array\|null | 工具调用增量（index/id/function{name,arguments}） | 按 index 累积；arguments 为 JSON 片段增量 | 本项目 tool_buffers 按 index 增量拼接 |

## 3. ⚠️ usage 位置差异（实测铁证，本项目踩坑）

| 端点 | usage 位置 | 证据 |
|---|---|---|
| **OpenAI 标准 / MiMo** | **独立尾块**（`choices: []` + usage） | raw_docs/02 第 12 块 |
| **DeepSeek** | **finish_reason 块**（`choices` 非空 + `finish_reason` + usage 同块） | raw_docs/01 第 33 块：`{"choices":[{"delta":{"content":""},"finish_reason":"length"}],"usage":{...}}` |

**约束（实现必须满足）**：遍历块时**任何块只要有 `usage` 字段即收取**（不能依赖 choices 是否为空）——否则 DeepSeek 场景 usage 全丢（历史 bug C，已修复）。

**额外约束**：SDK 官方注释——流被中断/取消时可能收不到末块 usage（估算兜底的必要性）。

## 4. usage 字段

与 01 完全相同（`CompletionUsage`：prompt/completion/total + details.reasoning/cached + DeepSeek 顶层双缓存字段）——流式尾块即整请求累计值，非增量。

## 5. 实测样例（2026-08-02）

```json
// DeepSeek 完成块（choices 非空 + usage）
{"choices":[{"index":0,"delta":{"content":"","reasoning_content":null},
  "logprobs":null,"finish_reason":"length"}],
 "usage":{"prompt_tokens":96,"completion_tokens":32,"total_tokens":128,
  "prompt_tokens_details":{"cached_tokens":0},
  "completion_tokens_details":{"reasoning_tokens":32},
  "prompt_cache_hit_tokens":0,"prompt_cache_miss_tokens":96}}
```

## 6. 本项目处理（计算点）

- `llm/adapter.py::_stream_compatible`：**先收 usage（任意块），再处理内容**；尾块 continue
- 事件流：text/reasoning/tool_call_delta 增量 + done（usage）
- `llm/client.py`：tool_buffers 按 index 增量累积；usage 缺失 → `_finalize_usage` 估算（estimated 标注）
