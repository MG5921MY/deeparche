# 协议规范 09：Function Calling（OpenAI 官方）

> 依据：platform.openai.com/docs/guides/function-calling（人工抓取原文）+ openai SDK 2.52.0 源码

## 1. 概述

Function Calling 让模型根据工具 schema 决定何时调用哪些函数，返回结构化调用参数，由客户端执行并回传结果。

## 2. 请求侧（Chat Completions 格式）

```json
{
  "tools": [{
    "type": "function",
    "function": {
      "name": "get_weather",
      "description": "...",
      "parameters": { "$schema": "...", "type": "object", "properties": {...}, "required": [...] },
      "strict": true
    }
  }],
  "tool_choice": "auto"  // auto | required | {"type":"function","name":"..."} | none
}
```

| 字段 | 作用 | 约束 |
|---|---|---|
| `tools[].type` | 固定 "function" | — |
| `function.name` | 工具名 | 模型匹配依据 |
| `function.parameters` | JSON Schema 定义输入参数 | 见 04/10（保守子集 + strict） |
| `function.strict` | 强制严格模式 | true 时 schema 完全确定输出形状 |
| `tool_choice` | 调用策略 | auto（默认，零/一/多）/ required（必须调）/ 指定函数 / none |

**Responses API 格式差异**：工具扁平化 `{type:"function", name, description, parameters, strict}`（无嵌套 function 对象）；调用在 output items 的 `function_call`（call_id）。

## 3. 响应侧

Chat：`message.tool_calls: [{id, type:"function", function:{name, arguments(JSON 字符串)}}]`
Responses：`output[]` 中 `{type:"function_call", call_id, name, arguments}`

## 4. 执行循环（harness 职责）

1. 发送消息+tools → 模型返回 tool_calls（或无）
2. 执行每个工具（并行）
3. 回传结果：Chat `role:"tool"` + `tool_call_id`；Responses `{type:"function_call_output", call_id, output}`
4. 继续直到模型无工具调用

**并行工具调用**：Chat 支持单消息多 tool_calls；Responses 同样（call_id 关联）。

## 5. 本项目处理

- 三协议工具格式转换：`adapter._tools_to_responses_format` / `_tools_to_claude_format` / compatible 直传
- 执行循环：`core/loop.py`（工具调用→并行执行→结果回传）
- 工具 schema 生成：`core/tools.py`（ToolDef → parameters JSON Schema）
