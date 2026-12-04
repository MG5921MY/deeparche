# 协议规范 10：Structured Outputs（OpenAI 官方）

> 依据：platform.openai.com/docs/guides/structured-outputs（人工抓取原文）

## 1. 概述

Structured Outputs 保证模型输出**严格符合** JSON Schema（JSON mode 的进化——JSON mode 只保证合法 JSON，不保证符合 schema）。

## 2. 启用方式

```
Chat:    response_format: {type: "json_schema", json_schema: {name, schema, strict: true}}
Responses: text: {format: {type: "json_schema", strict: true, schema: ...}}
工具参数: tools[].function.strict = true
```

## 3. 支持的 JSON Schema 特性（官方子集——2026-08-18 官网校监修正）

> 校监修正：此前表将 anyOf/pattern/minItems/maxItems/递归 $ref 列为不支持——
> **官方（developers.openai.com structured-outputs）均支持**——修正如下。

### 支持的类型（官方明确）

| 类型 | 约束 |
|---|---|
| `object` / `string` / `number` / `boolean` / `integer` / `array` / `enum` | 基础类型 |
| **`anyOf`** | **支持**（嵌套 schema 须各符合本子集）；**根级不得用 anyOf——根必须 object**（Zod discriminated union 顶层 anyOf 不工作） |

### 支持的属性约束（官方明确）

| 类别 | 约束 |
|---|---|
| string | **`pattern`（正则——支持）**；`format`：date-time/time/date/duration/email/hostname/ipv4/ipv6/uuid |
| number | `multipleOf` / `maximum` / `exclusiveMaximum` / `minimum` / `exclusiveMinimum` |
| array | **`minItems` / `maxItems`（完整支持）**；`items` |
| object | `properties` / `required` / `description` / `additionalProperties`（false——strict 强制） |
| `$ref` | **递归 schema 支持**（官方明确"Recursive schemas are supported"——`#/$defs/` 引用递归——无"仅一层"限制） |

### strict 模式强制（官方原文核实）

- `additionalProperties: false`；`required` 覆盖全部属性；所有属性必须 `type`
- 官方："All fields must be required"——未列出的关键字视为不支持（官方页面仅列支持清单——无独立"不支持表"——推断依据：不在支持清单即不支持）

### 与工具参数 schema 的关系

同一 JSON Schema 语法；工具参数允许宽松 schema，**strict 输出更严**（全部属性 required + additionalProperties:false）。

## 5. 本项目处理

- 工具参数 schema：用保守子集生成（type/description/properties/required/enum/items——跨厂商兼容底线）
- 结构化输出（response_format）：当前未启用（对话型 harness 输出自由文本为主）；如需可按协议启用
- 注意：与 07 文档的 MCP `structuredContent` 是不同协议的同名概念（MCP 工具结果结构化字段）
