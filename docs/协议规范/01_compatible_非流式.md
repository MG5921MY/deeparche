# 协议规范 01：OpenAI Chat Completions（compatible）— 非流式

> 依据：openai SDK（文档快照 2.44.0 types/completion_usage.py）+ 2026-08-02 真实端点原始数据
> **2026-09-18 注**：仓库当前依赖见 `pyproject.toml`（openai==2.52.0 量级）——**字段语义以本文实测与 `llm/stream_parser.py` 为准**；SDK 小版本号仅作历史依据。
> 用途：本项目输入/输出流设计的协议依据；覆盖 MiMo `/v1`、DeepSeek `/chat/completions` 等兼容端点
>
> **阅读须知**：usage 缓存字段、流式 usage 位置见 02；thinking 额外还有 **`reasoning_effort` 直传**（见下表）——不止 `extra_body.thinking`。

## 1. 请求

```
POST {base_url}/chat/completions
Authorization: Bearer {api_key}
Content-Type: application/json
```

### 请求体关键字段

| 字段 | 类型 | 必需 | 作用 | 约束/备注 |
|---|---|---|---|---|
| `model` | string | ✅ | 模型名（如 deepseek-flash / mimo-v2.5） | 端点决定可用集 |
| `messages` | array | ✅ | 对话消息（system/user/assistant/tool） | content 可为 string 或 content-part 数组（媒体块见协议 01 媒体扩展） |
| `stream` | bool | ✅ | false = 非流式（本文档） | true = 流式（见 02） |
| `max_tokens` | int | ❌ | 输出上限（本项目统一用 max_tokens；MiMo 兼容端点亦支持 max_completion_tokens） | 截断时影响 usage（reasoning 截断仍计费） |
| `stream_options.include_usage` | bool | ❌ | 流式时请求 usage 尾块 | **非流式无效**；DeepSeek 流式对该参数行为特殊（见 02） |
| `tools` | array | ❌ | 工具定义（function schema） | 本项目工具列表 |
| `extra_body.thinking` | dict | ❌ | 兼容端点思考开关：`{"type": "enabled"/"disabled"}` | 非标准字段；代码在 enabled 时发送 |
| `reasoning_effort` | string | ❌ | 思考深度档位直传（low/medium/high/xhigh/max 等） | **2026-09-18 补**：`THINKING_EFFORTS`；与 extra_body.thinking 同时使用；None=不发送 |

## 2. 响应（非流式）

```
ChatCompletion
├── id: string                请求 ID
├── model: string             实际模型
├── created: int              Unix 时间戳
├── choices: array            输出选择（本项目取 [0]）
│   └── message: object
│       ├── role: "assistant"
│       ├── content: string   文本输出
│       ├── reasoning_content: string|null   推理文本（MiMo/DeepSeek 兼容字段，非 OpenAI 标准）
│       └── tool_calls: array|null  工具调用（id/type/function{name,arguments}）
├── finish_reason: string     stop | length | tool_calls | content_filter
└── usage: CompletionUsage     计费用量（本节详注）
```

## 3. `usage`（CompletionUsage）字段详注

### 顶层（3 必填）

| 字段 | 类型 | 必填 | 干什么 | 作用 | 约束/备注 |
|---|---|---|---|---|---|
| `prompt_tokens` | int | ✅ | 提示（输入）侧 token 数 | 计费基础（未命中部分） | 含缓存读取部分？**否**——含全部输入（命中+未命中）；缓存拆分在 details |
| `completion_tokens` | int | ✅ | 生成（输出）侧 token 数 | 输出计费基础 | 含推理 token（reasoning 计入输出） |
| `total_tokens` | int | ✅ | prompt + completion 总和 | 上下文/成本汇总 | 服务端权威值 |

### `prompt_tokens_details`（可选对象）

| 字段 | 类型 | 必填 | 干什么 | 作用 | 约束/备注 |
|---|---|---|---|---|---|
| `cached_tokens` | int\|null | ❌ | 前缀缓存命中 token 数 | 缓存计费（低价）与缓存命中率 | **null = 端点未提供**（08-02 实测 MiMo null——按未命中保守计费）；**2026-08-17 复测：MiMo compatible 已返回**（实测 cache_read=192/249——system 断点命中；解析正常无需降级）；DeepSeek 同时提供顶层双字段（见下） |
| `audio_tokens` | int\|null | ❌ | 音频输入 token（多模态） | 音频计费明细 | 本项目未用（音频走 MiMo 变体块） |

### `completion_tokens_details`（可选对象）

| 字段 | 类型 | 必填 | 干什么 | 作用 | 约束/备注 |
|---|---|---|---|---|---|
| `reasoning_tokens` | int\|null | ❌ | 推理 token 数 | 推理计费明细；`completion - reasoning` ≈ 非推理输出 | 深度思考模型核心字段 |
| `accepted_prediction_tokens` | int\|null | ❌ | Predicted Outputs 命中 token | 预测输出特性 | 本项目未用 |
| `rejected_prediction_tokens` | int\|null | ❌ | Predicted Outputs 未命中 token | 同上；**仍计入计费** | 本项目未用 |
| `audio_tokens` | int\|null | ❌ | 音频输出 token | 音频输出计费 | 本项目未用 |

### DeepSeek 扩展（顶层，非 OpenAI 标准）

| 字段 | 类型 | 必填 | 干什么 | 作用 | 约束/备注 |
|---|---|---|---|---|---|
| `prompt_cache_hit_tokens` | int | ❌ | 缓存命中 token（顶层） | 与 details.cached_tokens 等价 | DeepSeek 双写两处，值一致；解析任取 |
| `prompt_cache_miss_tokens` | int | ❌ | 缓存未命中 token（顶层） | 未命中计费 | 缺失时可 `miss = prompt - hit` 推导 |

## 4. 实测样例（2026-08-02）

```json
// DeepSeek（含双缓存字段）
{"prompt_tokens": 96, "completion_tokens": 32, "total_tokens": 128,
 "prompt_tokens_details": {"cached_tokens": 0},
 "completion_tokens_details": {"reasoning_tokens": 32},
 "prompt_cache_hit_tokens": 0, "prompt_cache_miss_tokens": 96}

// MiMo（cached=null——端点不提供缓存字段）
{"prompt_tokens": 24, "completion_tokens": 32, "total_tokens": 56,
 "completion_tokens_details": {"reasoning_tokens": 14},
 "prompt_tokens_details": {"cached_tokens": null}}
```

## 5. 本项目处理（计算点）

- 解析：`llm/stream_parser.py::parse_compatible_usage`（双缓存字段兼容 + null 保守 miss 推导）
- 调用：`llm/adapter.py::_chat_compatible`（非流式 `resp.usage.model_dump()`）
- 约束：cached 为 null（MiMo）时按全部未命中计费（保守，成本不低估）
