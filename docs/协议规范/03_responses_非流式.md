# 协议规范 03：OpenAI Responses — 非流式

> 依据：openai SDK 2.44.0 `types/responses/response_usage.py`（官方 schema，源码级）+ 2026-08-02 实测
> 覆盖：DeepSeek `/responses`、MiMo `/v1/responses`

## 0. 模态边界（官方设计依据——2026-08-17 网络核实）

**Responses input item 官方枚举：`input_text` / `input_image` / `output_text` /
`refusal` / `function_call` / `function_call_output` 等——无音频/视频**。
官方回答（OpenAI DevDay 2025 官方帖员工回复）：音频 input item
"still being blocked"——**有意屏蔽而非遗漏**；官方 audio 指南原文：
"The Responses API docs currently describe text and image inputs with
text outputs. **For this audio-chat pattern, use Chat Completions with
an audio-capable model**"——音频能力设计在 Chat Completions 音频模型
（gpt-audio-1.5 / gpt-4o-audio-preview）与 Realtime 会话（低延迟语音），
request-based Responses 定位 = 文本+图像的 agentic 统一接口。视频同理
（视频理解 = 图片帧序列 vision 输入；无独立 video item）。
——本项目 media.py 门控（responses 音频/视频 400 拒绝）与官方设计一致。

## 1. 请求

```
POST {base_url}/responses
Authorization: Bearer {api_key}
```

### 请求体关键字段

| 字段 | 类型 | 必需 | 作用 | 约束/备注 |
|---|---|---|---|---|
| `model` | string | ✅ | 模型名 | DeepSeek responses 端点**两模型（deepseek-v4-pro / deepseek-flash）均支持**（2026-09-11 官方文档更新） |
| `input` | array | ✅ | 无状态 items：`{"role":"system"/"user", "content": [...]}`；assistant 工具调用 `{"type":"function_call",...}`；工具结果 `{"type":"function_call_output",...}` | **与 Chat 格式不同**——项目 adapter 转换（`_messages_to_responses_input`）；推理必须回传（reasoning item）否则多轮报错 |
| `stream` | bool | ✅ | false = 非流式（本文档） | — |
| `max_output_tokens` | int | ❌ | 输出上限 | 截断 → 终态 incomplete（见 04） |
| `reasoning` | object | ❌ | `{"effort": "low"/"medium"/"high"}` 思考档位 | 本项目 /thinking 映射 |
| `tools` | array | ❌ | 工具（responses 格式） | — |

### input 的 content 块类型（本项目媒体相关）

| 块类型 | 结构 | 作用 | 约束 |
|---|---|---|---|
| `input_text` | `{"type":"input_text","text":...}` | 文本输入 | **responses 端点只认 input_text**（实测 image_url/text 块 400） |
| `input_image` | `{"type":"input_image","image_url":...}` | 图片输入 | MiMo responses 支持（实测）；格式白名单 bmp/gif/png/jpeg/webp |
| `input_audio` | `{"type":"input_audio","input_audio":{"data","format"}}` | 音频输入 | 标准格式；MiMo responses 实测 400（不支持） |
| `input_file` | `{"type":"input_file","file_data":...}` | 文件输入 | MiMo responses 实测 400 |

## 2. 响应（非流式）

```
Response
├── id: string
├── object: "response"
├── status: "completed" | "incomplete" | "failed"
├── created_at: int
├── model: string
├── output: array
│   ├── {"type":"reasoning","content":[{"type":"reasoning_text","text":...}],"summary":[...]}
│   └── {"type":"message","role":"assistant","content":[{"type":"output_text","text":...}]}
├── incomplete_details: {"reason":"max_output_tokens"|"content_filter"}|null
└── usage: ResponseUsage（本节详注）
```

## 3. `usage`（ResponseUsage）字段详注——**5 字段全部必填**

| 字段 | 类型 | 必填 | 干什么 | 作用 | 约束/备注 |
|---|---|---|---|---|---|
| `input_tokens` | int | ✅ | 输入 token 总数 | 计费基础 | 含缓存命中部分（拆分在 details） |
| `input_tokens_details` | InputTokensDetails | ✅ | 输入明细 | — | 对象本身必填 |
| `output_tokens` | int | ✅ | 输出 token 总数 | 输出计费 | 含推理 |
| `output_tokens_details` | OutputTokensDetails | ✅ | 输出明细 | — | 对象本身必填 |
| `total_tokens` | int | ✅ | 输入+输出总和 | 成本/上下文汇总 | 服务端权威 |

### `input_tokens_details`（单字段，必填 int）

| 字段 | 类型 | 必填 | 干什么 | 作用 | 约束/备注 |
|---|---|---|---|---|---|
| `cached_tokens` | int | ✅ | 前缀缓存命中 token | 缓存计费与命中率 | **旧字段 `cache_read_input_tokens`/`cache_creation_input_tokens` 已从 SDK 2.44 彻底移除**——只认本字段 |

### `output_tokens_details`（单字段，必填 int）

| 字段 | 类型 | 必填 | 干什么 | 作用 | 约束/备注 |
|---|---|---|---|---|---|
| `reasoning_tokens` | int | ✅ | 推理 token | 推理计费明细 | `output - reasoning` ≈ 非推理输出 |

## 4. 实测样例（2026-08-02）

```json
// DeepSeek
{"input_tokens": 96, "input_tokens_details": {"cached_tokens": 0},
 "output_tokens": 32, "output_tokens_details": {"reasoning_tokens": 7},
 "total_tokens": 128}

// MiMo（details 对象存在但内容为空 {}——子字段缺失按 0）
{"input_tokens": 24, "input_tokens_details": {},
 "output_tokens": 32, "output_tokens_details": {"reasoning_tokens": 12},
 "total_tokens": 56}
```

**约束注意**：MiMo 的 details 可能为空对象（字段缺失）——解析必须容忍（get_nested 默认 0），不能因 details 存在但无子字段而报错。

## 5. 本项目处理（计算点）

- 解析：`llm/stream_parser.py::parse_responses_usage`（嵌套 details + Chat 回退双覆盖）
- 调用：`llm/adapter.py::_chat_responses`（非流式 `resp.usage.model_dump()`）
- 消息转换：`_messages_to_responses_input`（Chat → Responses items；推理回传）
