# 协议规范 05：Anthropic Messages（claude）— 非流式

> 依据：anthropic SDK 0.120.2 `types/usage.py`（官方 schema，源码级）+ 2026-08-02 实测
> 覆盖：MiMo `/anthropic`、DeepSeek `/anthropic` 兼容端点

## 0. 模态边界（官方设计依据——2026-08-17 网络核实）

**Anthropic Messages API 官方从未支持音频/视频输入**（官方文档仅有
image 块 + document/PDF；Claude 视觉 = image content block，图片按
28×28 像素 = 1 visual token 计费）——音频/视频不在 Anthropic 能力内
（模型文本+视觉定位）。本项目实测一致：mimo /anthropic 对 audio 块
HTTP 200 但内容丢失（模型无感知）、deepseek /anthropic 400 拒绝——
两者都符合官方 Messages 设计（无 audio 块类型）。
——本项目 media.py 门控（claude 仅 image）与官方设计一致。

## 1. 请求

```
POST {base_url}/v1/messages
x-api-key: {api_key}
anthropic-version: 2023-06-01
```

### 请求体关键字段

| 字段 | 类型 | 必需 | 作用 | 约束/备注 |
|---|---|---|---|---|
| `model` | string | ✅ | 模型名 | — |
| `max_tokens` | int | ✅ | 输出上限 | **必填**（本项目兜底 128000 防深度思考截断） |
| `messages` | array | ✅ | 对话（user/assistant） | content 为块数组（text/image/tool_use/tool_result/thinking） |
| `system` | string \| array | ❌ | 系统提示 | 本项目数组形态 + cache_control 断点（见 §4） |
| `tools` | array | ❌ | 工具 | — |
| `thinking` | object | ❌ | `{"type":"enabled","budget_tokens":N}` 思考 | 启用时输出含 thinking 块 |

**thinking 模式演进（2026-08-18 官网校监——docs.claude.com extended-thinking）**：
- `{"type":"enabled","budget_tokens":N}`（手动 extended thinking）：**Claude 4.6 已弃用**（请求仍成功）；
  **Claude 4.7+ 拒绝（400）**；4.5 及更早 = 唯一模式；Mythos Preview 双模式支持
- 新模型（4.7+）用 **`{"type":"adaptive"}`**（自适应思考）+ effort 控制深度
- 缓存关联：**budget_tokens 变化会失效缓存断点**（budget 渲染进 prompt——与切换 thinking 模式同级影响）
- 本项目现状：max_tokens 兜底 128000 + thinking 参数透传——接入 4.7+ 模型时需
  按模型适配 adaptive（待办登记——当前端点 MiMo/DeepSeek 无此约束）

### 消息块类型（本项目相关）

| 块类型 | 结构 | 作用 | 约束 |
|---|---|---|---|
| `text` | `{"type":"text","text":...}` | 文本 | — |
| `image` | `{"type":"image","source":{"type":"base64"/"url","media_type","data"}}` | 图片 | MiMo claude 支持（实测 base64/url 双形式） |
| `tool_use` | `{"type":"tool_use","id","name","input"}` | assistant 工具调用 | tool_result 必须引用其 id |
| `tool_result` | `{"type":"tool_result","tool_use_id","content"}` | 工具结果（user 消息内） | — |
| `thinking` | `{"type":"thinking","thinking":...}` | 推理内容（thinking 模式） | 回传保持多轮 |

## 2. 响应（非流式）

```
Message
├── id: string
├── type: "message"
├── role: "assistant"
├── model: string
├── content: array            text / tool_use / thinking 块
├── stop_reason: "end_turn"|"max_tokens"|"tool_use"|"stop_sequence"
├── usage: Usage              （本节详注）
└── service_tier: "standard"|"priority"|"batch"|null
```

## 3. `usage`（Anthropic Usage）字段详注——**9 字段（2 必填 + 7 可选）**

| 字段 | 类型 | 必填 | 干什么 | 作用 | 约束/备注 |
|---|---|---|---|---|---|
| `input_tokens` | int | ✅ | 输入 token（**不含缓存**） | 未命中输入计费 | Anthropic 语义：input_tokens 本身是 non-cached；总输入 = input + cache_creation + cache_read |
| `output_tokens` | int | ✅ | 输出 token（含推理） | 输出计费 | 权威计费总额 |
| `cache_creation_input_tokens` | int\|null | ❌ | 创建缓存条目的 token | 缓存写入计费 | null = 未创建 |
| `cache_read_input_tokens` | int\|null | ❌ | 从缓存读取的 token | 缓存命中计费 | null = 未命中；MiMo 实测 192（system 断点命中） |
| `cache_creation` | object\|null | ❌ | 缓存创建按 TTL 明细（`ephemeral_1h_input_tokens`/`ephemeral_5m_input_tokens`） | 缓存成本细分 | 本项目未细分 |
| `output_tokens_details` | object\|null | ❌ | 输出明细 | — | 见下 |
| `inference_geo` | string\|null | ❌ | 推理地理区域 | 观测 | 本项目透传忽略 |
| `server_tool_use` | object\|null | ❌ | 服务端工具请求数（web_fetch/web_search） | 服务端工具计费 | 本项目未用 |
| `service_tier` | "standard"\|"priority"\|"batch"\|null | ❌ | 服务等级 | 定价档位 | 透传忽略 |

### `output_tokens_details`（可选对象，单字段必填 int）

| 字段 | 类型 | 必填 | 干什么 | 作用 | 约束/备注 |
|---|---|---|---|---|---|
| `thinking_tokens` | int | ✅ | 推理（思考）token 数 | 推理明细 | **注意字段名是 thinking_tokens（非 OpenAI 的 reasoning_tokens）**；`output - thinking` ≈ 非推理输出；MiMo/DeepSeek 端点实测该对象为 null（不提供） |

## 4. Prompt caching（cache_control）

| 字段 | 类型 | 必填 | 干什么 | 约束/备注 |
|---|---|---|---|---|
| `cache_control.type` | "ephemeral" | ✅ | 缓存断点类型 | 挂在 content block 上（本项目 system 文本块） |
| `cache_control.ttl` | "5m"\|"1h" | ❌ | 缓存 TTL | 默认 5m；本项目用默认（未显式设置） |

## 5. 实测样例（2026-08-02）

```json
// MiMo（system 断点命中缓存 192）
{"input_tokens": 62, "output_tokens": 32, "cache_read_input_tokens": 192,
 "cache_creation_input_tokens": null, "output_tokens_details": null}

// DeepSeek（无缓存）
{"input_tokens": 90, "output_tokens": 32, "cache_read_input_tokens": 0,
 "cache_creation_input_tokens": 0, "output_tokens_details": null,
 "service_tier": "standard"}
```

**约束注意**：端点可能返回 null（如 MiMo `cache_read_input_tokens` 为 null 时 `getattr` 默认值不生效）——解析必须 `or 0` 兜底防 None 污染（历史坑，已修复）。

**2026-08-17 实测补充（deepseek-claude 恒定协议开销）**：同消息
（"说你好"×N）对照 compatible vs claude 的 input——内容 token 化完全
一致（增量相同），但 claude 协议含**恒定 ~79 tokens 协议开销**
（短消息 6 vs 85、长消息 64 vs 143——差值恒定）。消息格式转换产物
正常（无冗余）——开销来自 deepseek-claude 端点对 Anthropic 格式请求
的服务端计数（实计权威，客户端不可消减）。

## 6. 本项目处理（计算点）

- `llm/adapter.py::_chat_claude`：Usage(input, output, cache_read `or 0`, reasoning=`_claude_thinking_tokens`（thinking_tokens 字段）)
- 缓存断点：system 文本块 + `cache_control: {"type": "ephemeral"}`
