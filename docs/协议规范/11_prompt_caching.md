# 协议规范 11：Prompt Caching（Anthropic 官方）

> 依据：docs.claude.com/en/docs/build-with-claude/prompt-caching（人工抓取原文 155KB 全量）+ anthropic SDK 0.120.2
>
> **阅读须知（2026-09-18 追加——防误读）**
> 1. 本文前半为 **Anthropic 官方协议事实**；第 5–7 节含 **OpenAI/DeepSeek/MiMo 分层与实测**——
>    **不得**把 Anthropic「tools 变化 → 全缓存失效」写成全网唯一真相。
> 2. **DeepSeek/MiMo 实测优先**：兼容端点上 tools 变动 **实测不改变** cache_read（2026-08-18 探针）——
>    端点/SDK 升级后须复测，不得只信本文快照。
> 3. **项目缓存定案（后续 Agent 必读）** 见文末 §0。

## 0. 项目缓存定案（后续任务必读——2026-09-18）

在 ROADMAP 缓存稳定铁律与本文实测之上，**执行层定案**如下：

| 策略 | 内容 |
|------|------|
| 会话内红线 | **system 字节** + 发给模型的 **tools schema**（name/description/parameters）**无说明不改** |
| Claude 默认路径 | **system 单断点** + `cache_control: ephemeral`（保持现状；不为 kilo 多断点改造默认路径） |
| DeepSeek/MiMo 主路径 | tools **实测不参与**缓存计算——主产品路径不因 tools 文案过度设计 |
| OpenAI 官方 | tools 参与前缀；显式 `prompt_cache_options` 仅 **opt-in**（`ProtocolAdapter.prompt_cache`），默认零行为 |
| 动态能力 | 视图/注册表 + user 通道通知；**禁止**为了缓存而冻结产品合法工具演进 |
| 跨版本改描述 | 允许；发行说明写「**缓存纪元**」（Anthropic 首轮可能全失效一次——预期成本） |
| 结构任务（R4-2 等） | 只动构造面；**禁止**无说明改 tools/system；验收含协议守卫 |
| F8（若未来实现） | `cancel_factory` **不得**进入 list_schemas / tools JSON |
| 使用本文时 | 换端点 / 升 SDK / 改 adapter → 跑 `test_adapter_protocol` + 真实调用抽样 usage/缓存字段 |

## 1. 概述

缓存提示前缀（system/tools/messages 断点前内容）降低延迟与成本——命中读取 = **0.1×** 基础输入价（省 90%）。

## 2. 启用方式

```
顶层自动缓存：  请求顶层加 cache_control（整个提示前缀缓存）
显式断点：      在单个 content block 上加 cache_control
  {"type": "text", "text": "...", "cache_control": {"type": "ephemeral"}}
```

| 参数 | 值 | 说明 |
|---|---|---|
| `type` | "ephemeral" | 唯一类型 |
| `ttl` | "5m"（默认）/ "1h" | 5 分钟缓存写入 = 1.25× 输入价；1 小时 = 2× 输入价；命中读取 = 0.1× |

## 3. 关键约束（本项目必须遵守）

| 约束 | 值 |
|---|---|
| **最小可缓存 token** | **1024**（Opus 4.1/4、Sonnet 4.5/4/3.7）；4096（Haiku 4.5）；2048（Haiku 3.5/3）——不足静默不缓存 |
| **断点数量上限** | **最多 4 个** cache breakpoint |
| 缓存键 | 断点前全部 block 的顺序哈希（累积）；命中检查从断点向前 20 个 block 窗口回溯 |
| 失效 | 修改断点前内容、切换 thinking 参数、改变图像/tool 设置均破坏缓存 |
| 计费字段 | `cache_read_input_tokens` + `cache_creation_input_tokens` + `input_tokens`（input_tokens 不含缓存部分） |
| thinking 块 | 不能直接标 cache_control；可随前序 assistant turn 被动缓存 |

## 4. 本项目处理

- `adapter._chat_claude` / `_stream_claude`：system 文本块 + `cache_control: {"type": "ephemeral"}`（默认 5m）✓
- 断点位置：system 一处（≤4 约束满足 ✓）
- 约束检查：
  - system ≥1024 token 才实际缓存——本项目 system（含工具描述）通常 >1024 ✓
  - 缓存命中显示：usage.cache_read_input_tokens（05/06 文档）✓
- **tools 参与缓存且在最前（2026-08-18 官方核实修正）**：缓存前缀顺序 =
  **tools → system → messages**（tools 在提示最前）；缓存单元 = 断点前
  全部前缀的**累积哈希**（"changing any block at or before the breakpoint
  produces a different hash"）。官方失效表：**Modifying tool definitions
  (names, descriptions, parameters) → Tools ✘ / System ✘ / Messages ✘ =
  整个缓存失效**（层级变化使该层及后续全部失效）。因此：
  - 工具描述/参数文案更新（如 subagent timeout_ms 文案）→ Anthropic 系
    **缓存整体失效一次**（重写 tools+system——之后稳定）——跨版本升级
    影响旧会话 resume 首轮；新会话从头缓存无影响
  - **会话内 tools 字节稳定**是缓存命中基础（与 system 同等级）——
    MCP restart 等运行期工具变更即使 schema 不变，也不应改变 tools 字节
- **未文档化的风险**：若未来加 tools 断点，需保持 ≤4 且断点前内容稳定（与缓存安全红线一致：system 会话内 byte-stable）

## 5. 待研究：Anthropic tools 变更失效的缓解方案（2026-08-18 记录）

### 问题（官方核实——docs.claude.com prompt-caching 原文）

- 缓存前缀顺序 **tools → system → messages**（tools 在最前）；缓存单元 =
  断点前全部前缀的**累积哈希**——官方失效表：**Tool definitions 变化
  （名称/描述/参数）→ Tools ✘ / System ✘ / Messages ✘ = 整个缓存失效**
- 触发场景（本项目）：
  - 跨版本升级：工具描述/参数文案变化（如 subagent timeout_ms 文案）→
    旧会话 resume 首轮缓存命中结果按端点分层（见下——resume 场景）——
    新会话从头无影响
  - `/agent` 切换：工具视图变化（allow/deny 过滤）→ 会话内变更（语义
    正确——模型须重新认知工具集；低频显式操作——接受）
  - MCP restart：schema 不变 → tools 字节不变 → **不失效** ✓

**resume 场景补充（2026-08-18——旧会话恢复 + 新工具集）**：
- 前提：resume 重建的 system/历史字节与保存时一致（11 文档第 4 节——
  重建消息与保存时字节一致）——下述分层仅针对 tools 数组变动；system
  变动（版本升级框架提示词/环境快照）是独立维度——全协议失效
- 分层（按端点——与第 7 节实测一致）：
  - **DeepSeek/MiMo 兼容端点（三协议）**：tools 不参与缓存计算（实测
    12/12——cache_read 恒保持）——tools 变动不改变缓存命中结果——resume
    首轮 system/历史缓存命中保持（实测快照 2026-08-18——厂商内部实现
    可能随时间变化）
  - **OpenAI 官方端点（responses/chat）**：tools 参与前缀——前缀匹配机制
    下变化点之前的命中保留——tools 段成本重付——system/历史命中保持
    （机制推导——OpenAI 未公布 tools 在缓存前缀中的精确顺序——GPT-5.6
    官方端点未实测）
  - **Anthropic 官方端点（claude）**：tools 变化 → 断点前全部前缀累积
    哈希变化——system 段缓存条目失效——首轮重写（1.25× 成本）——之后
    稳定

### 影响面校监（2026-08-18 浏览器逐协议核对官方文档——修正此前"仅 Anthropic"错误结论）

| 协议 | 端点 | 官方文档 | tools 参与缓存 | 证据 |
|------|------|---------|---------------|------|
| claude | Anthropic | docs.claude.com/.../prompt-caching | ✅ 参与（变化→全失效） | 前缀顺序 tools→system→messages；累积哈希；失效表 Tool definitions ✘✘✘ |
| responses | OpenAI | developers.openai.com/.../prompt-caching | ✅ 参与（变化→命中率降低） | "Tool definitions, tool ordering, and structured output schemas **contribute to the prompt prefix**. Changes to tool descriptions, parameter schemas, schema keys, or ordering can reduce cache reuse" |
| compatible | OpenAI Chat Completions | 同页面（Responses/Chat Completions content switcher——通用条款） | ✅ 参与（同上） | 页面通用 best practices 适用于两者；计费字段 prompt_tokens_details.cached_tokens |
| compatible | **DeepSeek** | api-docs.deepseek.com/zh-cn/guides/kv_cache | **不参与（实测优先——2026-08-18 探针 12/12）**——文档未说明 tools（缓存匹配 user input 前缀）——按协议判断与实测冲突时**以实测为准**（见第 7 节） | 中文文档：硬盘缓存"只匹配用户输入的前缀部分"；实测 cache_read 恒保持 |
| compatible | **MiMo** | mimo.mi.com/docs（welcome——无缓存文档——确认**兼容 OpenAI Responses API**） | **不参与（实测优先——同 DeepSeek）** | 实测 cache_read 恒保持（含 /anthropic 端点） |

**修正结论**：
- tools 字节变化影响缓存的范围（实测优先）：claude 官方 + OpenAI 官方
  明确参与；**DeepSeek/MiMo 实测不参与**（按协议判断与实测冲突——以实测
  为准——第 7 节铁证）
- **失效范围机制差异**（关键）：
  - **claude（官方端点）= 单条目累积哈希——tools 变化 → tools+system+
    messages 全部失效**（断点前一个 hash——tools 在前缀最前——结构决定
    全有或全无）
  - **OpenAI 系（responses/chat completions）= 最长前缀匹配——tools 变化
    → 变化点之前的命中保留——只需重付 tools 变更段成本**（机制推导——
    OpenAI 未公布 tools 在缓存前缀中的精确顺序）
  - **DeepSeek/MiMo = tools 不参与缓存计算——命中结果不变**（实测）
- 通用原则（全协议成立）：**tools 字节不变（MCP restart 同 schema / 会话内稳定）→ 不失效**——失效只看请求时刻字节

### 参考（.tmp/参考项目/kilocode-main 实读）

- kilo 显式缓存策略引擎（packages/llm/src/cache-policy.ts）：cache "auto"
  在 Anthropic 标记 **last tool + last system part + latest user message**
  三断点（≤4）——tools 稳定时 tools 块也命中省 token；变化时失效（协议
  事实——kilo 同样接受）
- kilo 多 provider 透传（opencode/src/provider/transform.ts L332-354）：
  anthropic cacheControl / bedrock cachePoint / openaiCompatible
  cache_control / copilot 等各自特定标记
- kilo 无"防 tools 失效"机制——优化的是稳定期缓存粒度

### 候选方向（未来研究——未实施）

1. **先量化**：Anthropic 端点 cache-diagnostics（官方 beta——2026 新增）
   实测命中率——若 Anthropic 非主力协议则维持现状（零成本）
2. **kilo 式断点策略引擎**：tools 断点标记（稳定期省 token）+ 可配置粒度
   ——变更失效仍是协议事实（无法回避——只优化稳定期）
3. **tools 字节稳定化（治本方向）**：工具描述模板化——**易变信息不进
   tools 描述**（可变文案经 user 注入/通知）——跨版本 tools 字节不变——
   旧会话 resume 零失效；代价：限制描述演进（新功能描述更新须走 user）
4. **最小干预**：接受跨版本首轮失效（一次性 1.25× 重写——成本有限）——
   不做额外机制——当前已是最小方案

### 结论（现状）

- 当前策略（system 一处断点 + tools 不标记）是**保守稳定**选择
- 失效影响面（2026-08-18 校监修正）：tools 变化影响**全协议**——
  claude 全失效（累积哈希）/OpenAI 系部分失效（前缀匹配——变化点前命中
  保留）——触发场景：跨版本首轮（旧会话 resume）+ /agent 切换（低频）
- 待办登记：.tasks/TODO——未来按方向 1 → 3 → 2 优先级研究

## 6. 厂商原生规避机制（2026-08-18 官网+SDK 校监——已核实部分）

> 来源：developers.openai.com prompt-caching（浏览器核实）+ anthropic-sdk-python
> main 分支源码（GitHub 核实）+ 本地 SDK（0.120.2/2.52.0）字段检查。

### OpenAI 显式断点机制（全部核实——官方文档原文）

- `prompt_cache_breakpoint: {"mode": "explicit"}`——挂**内容块**（input_text 等——
  顶层 instructions 不能挂——400）；`prompt_cache_options.mode` implicit/explicit；
  `prompt_cache_options.ttl` 唯一支持值 `30m`
- **4 写 / 50 读**："Each request can create up to four new cache writes...
  For cache reads, OpenAI considers up to the latest 50 breakpoints"
- 核心语义："**A change after the breakpoint does not invalidate the earlier
  cached prefix**"——breakpoint 后内容随便变——前缀命中保持
- `prompt_cache_key`（GPT-5.6 建议设置——improved matching；~15 req/min/key 限流）
- **计费**：读 0.1× / **写 1.25×**（官方明确——Anthropic/OpenAI 同构——无"无写入附加费"）
- **SDK 现状**：openai 2.52.0 类型**无** prompt_cache 字段——官方 API 有——
  **需 extra_body 透传**（本项目先例：response_format 拧巴修复）
- **协议范围（2026-08-18 审查注明）**：`breakpoints.system` 仅 **responses
  协议**生效（`_messages_to_responses_input` 构造 input_text 块）——
  **compatible 协议不支持**（`_prepare_messages` 无块构造——Chat 内容块
  breakpoint 未实现）——配置了但在 compatible 下**静默不生效**（无 warn——
  已知限制：P3 面向官方 OpenAI responses 端点场景）
- MiMo/DeepSeek：无此字段（未知行为——仅官方端点可用）

### Anthropic mid-conversation tool changes（2026-08-18 二次校监——证据等级修正）

**事实判定（证据分级）**：
- ✅ **机制真实（第三方双源交叉确认）**：dreaming.press（swap-agent-tools 详解——
  完整机制/placement rules/plain dict 传递）+ claude-news.today（2026-07-26 简报——
  "Claude API opened a beta... announced 7/24"——支持模型 Fable 5 / Mythos 5 /
  Opus 4.8 / Opus 5——未列 Sonnet 5）——两源独立一致
- ⚠️ **官方文档不可达**：用户提供的官方 URL 校监——Anthropic 侧 4 个 URL
  （release-notes / opus-5 模型页 / mid-conversation-tool-changes 用法页 /
  context-building/prompt-caching）**全部 404 或内容不符**（release-notes 重定向
  到 system-prompts 页——无 beta 记录）——**官方公开文档未收录或深链无效**
- ✅ **SDK 半支持**：`ToolParam.defer_loading: bool`（main 分支——注释关联
  tool search）+ `tool_reference_block` + `tool_search_*`（2025-11-19）——
  **无 tool_addition/tool_removal 类型**（与第三方"SDK typings lag the new
  blocks——pass as plain dicts"自洽——类型滞后非不存在）
- **双机制区分（第三方原文）**：tool search = 发现（模型自检索——
  "schemas are appended, not swapped"）；mid-conversation tool changes =
  **控制**（app 决定工具集变化并声明——tool_addition/removal 挂
  `{"role":"system"}` 消息——在缓存前缀之后——tools 数组字节不变——缓存存活）
- **本地 SDK 现状**：anthropic 0.120.2 无 defer_loading——需升级

**结论（修正）**：tool_addition/tool_removal **不是虚构**——真实 beta（第三方
双源）——但官方文档/本地 SDK 未覆盖（类型滞后）——实施前需官方文档确认
（证据等级：第三方 + SDK 字段部分——官方缺失——诚实标注）。

### 本项目应用评估（工具变更规避的可行路径）

| 路径 | 可行性 | 代价 |
|------|--------|------|
| 维持现状（system 断点——tools 变化失效一次） | ✅ 当前 | 仅 Anthropic 跨版本首轮/低频切换 |
| OpenAI 显式断点（extra_body 透传——system 后断点——tools 变不失效） | 中（SDK 无类型——透传；需 GPT-5.6 系端点） | adapter 扩展 + 端点支持 |
| Anthropic defer_loading + tool search | 低（需 SDK 升级 + tool_search 工具配置 + 模型支持未证实） | 架构级（工具检索语义变化） |
| tools 字节稳定化（描述模板化——易变信息走 user） | ✅ 协议无关治本 | 描述演进受限（R12 方向 3） |

## 7. 兼容端点实测：tools 变动对缓存命中影响（2026-08-18——真实 API 探针）

> 探针：`.tmp/tools-cache-probe/probe_tools_cache.py`（3 协议 × 2 模式 × 2 厂商
> = 12 组合；R1 基线→R1' 复测→R2 变体（描述加字）→R3 回基；system ≥2048 tokens）
> 完整数据与异常值说明：`.tmp/tools-cache-probe/RESULTS.md`

### 实测结论（12/12 组合——变体首现冷测）

| 厂商 | 协议 | 变体 cache_read | 判定 |
|------|------|----------------|------|
| MiMo | compatible/responses/claude（×chat/stream） | 恒 2112（miss +5-7） | ✅ **tools 不参与缓存** |
| DeepSeek | compatible/responses/claude（×chat/stream） | 恒 2048/2176（miss +5-7） | ✅ **tools 不参与缓存** |

**关键：两厂商的 /anthropic（claude 协议）端点均被内部优化**——tools 描述变化
cache_read 恒保持——与官方 Anthropic（累积哈希——tools 变化全失效）行为不同。
即使 adapter 恒挂 system cache_control 断点——tools 不在其缓存前缀计算内。
变体变化成本 = tools 段自身全价（本就全价——零额外惩罚）。

**对本项目意义**：主力端点（MiMo/DeepSeek）下——tools 字节变化（跨版本描述
文案/MCP 重注册同 schema/agent 切换）**对缓存命中零影响**——"Anthropic 协议
tools 变化失效"担忧在这些端点不成立；切 Anthropic 官方端点时官方失效语义
仍适用（第 5 节）。

**测量边界（诚实标注）**：
- 覆盖"描述文字变化"（最小扰动）——工具增删/顺序变化未测（推断同语义——
  严格结论限于描述变化）
- 端点行为是厂商内部实现——结论为 2026-08-18 实测快照——可能随时间变化
- 异常值：首次运行 DeepSeek responses/chat 出现过一次全 miss（不可复现——
  两次复核稳定命中——判定为端点缓存瞬态——已排除）
