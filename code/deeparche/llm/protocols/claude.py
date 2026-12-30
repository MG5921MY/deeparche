"""claude 协议策略（Phase 2 2026-10-21）。"""

from __future__ import annotations

import json
from typing import Any, Callable, Iterator, Mapping

from deeparche.llm.protocols import register_protocol
from deeparche.llm.protocols.common import (  # noqa: F401
    StreamCloser, Usage, _CLAUDE_FALLBACK_MAX_TOKENS, _SAMPLING_WIRE,
    _claude_thinking_tokens, _normalize_anthropic_usage, extract_json,
    iter_sdk_stream, media_block, parse_compatible_usage,
    parse_responses_usage, placeholder,
)


def _kwargs_claude(adapter, messages, tools, capabilities,
                   response_format, *, stream: bool,
                   max_tokens: int | None = None,
                   reasoning=(), timeout: float | None = None) -> dict[str, Any]:
    system, claude_messages = adapter._messages_to_claude_format(
        messages, capabilities, reasoning=reasoning)
    kwargs: dict[str, Any] = {
        "model": adapter.model,
        "max_tokens": (max_tokens if max_tokens is not None
                       else (adapter.max_output_tokens
                             or _CLAUDE_FALLBACK_MAX_TOKENS)),  # 见常量注释
        "messages": claude_messages,
        "stream": stream,
    }
    if timeout is not None:
        # CMP-2B：per-request inactivity read timeout（httpx per-read 重置）
        kwargs["timeout"] = float(timeout)
    if system:
        # Anthropic prompt caching：系统消息 content block + cache_control 断点
        # 2026-10-21 TTL：prompt_cache.ttl（5m|1h）透传到 cache_control；
        # 未配置 = 原来的 ephemeral（5m）字节。
        _pc = adapter.prompt_cache or {}
        _ttl = _pc.get("ttl") or (_pc.get("options") or {}).get("ttl")
        _cc: dict[str, Any] = {"type": "ephemeral"}
        if _ttl in ("5m", "1h"):
            _cc["ttl"] = _ttl
        kwargs["system"] = [
            {"type": "text", "text": system, "cache_control": _cc}
        ]
    if tools:
        kwargs["tools"] = adapter._tools_to_claude_format(tools)
    if adapter.thinking.enabled:
        kwargs["thinking"] = {"type": "enabled", "budget_tokens": adapter.thinking.budget_tokens}
    # 2026-08-17（结构化输出透传——真实端点实测纠正）：此前注释
    # "claude 无原生 response_format——忽略（提示词+extract_json 兜底）"
    # ——但 mimo/deepseek 的 /anthropic 兼容端点**实测透传成功**
    # （extra_body.response_format——deepseek 返回纯 JSON、mimo 返回
    # code block JSON——端点能力差异）。修复：透传 + extract_json
    # 客户端校验保留双保险（mimo code block 仍需兜底解析）。
    if response_format:
        kwargs["extra_body"] = {"response_format": response_format}
    adapter._merge_sampling(kwargs)
    adapter._merge_request_extensions(kwargs)
    adapter._merge_request_headers(kwargs)
    return kwargs

def _chat_claude(adapter, messages, tools, capabilities=None,
                 response_format=None, *, max_tokens=None):
    client = adapter._sdk()
    # R2 2026-09-16：请求 kwargs 经公共构建（与 _stream_claude 同源）
    kwargs = adapter._kwargs_claude(messages, tools, capabilities,
                                 response_format, stream=False,
                                 max_tokens=max_tokens)

    resp = client.messages.create(**kwargs)

    content = ""
    tool_calls = []
    reasoning = ""
    for block in resp.content:
        if block.type == "text":
            content += block.text
        elif block.type == "tool_use":
            tool_calls.append({"id": block.id, "name": block.name,
                               "arguments": block.input or {}})
        elif block.type == "thinking":
            reasoning += block.thinking
    # 2026-08-17（D1 修复——claude 语义统一）：Anthropic 的 input_tokens
    # **不含缓存**（缓存单独计费字段——三处证据：协议审计文档
    # docs/协议规范/11_prompt_caching.md L30 / SDK 源码字段注释 /
    # EXPERIENCE 20260802 第 5 条）。此前只填 API 原值——恒等校验
    # （input == cached + miss）必失败误报 ⚠，且 cache_miss 恒 0 导致
    # 缓存命中轮**输入价格低估**（miss 部分漏算）。修复：统一"总输入"
    # 口径（与 compatible 一致）——input = API.input + read + creation；
    # miss = API.input + creation（creation 与 miss 同价计费——归入
    # 非缓存读取组）。or 0：端点可能返回 null（如 mimo claude——
    # EXPERIENCE 第 6 条）
    _t_in, _c_read, _c_miss, _c_creation = _normalize_anthropic_usage(resp.usage)
    usage = Usage(
        input_tokens=_t_in,  # 总输入（含缓存）
        output_tokens=resp.usage.output_tokens,
        cache_read_tokens=_c_read,
        cache_miss_tokens=_c_miss,  # 非缓存读取（creation 同价归入）
        cache_write_tokens=_c_creation,  # 写缓存档分列（2026-10-02 预留——miss 子集）
        # 推理 token：Anthropic 官方字段 output_tokens_details.thinking_tokens
        # （注意：非 OpenAI 的 reasoning_tokens 命名——见 anthropic SDK usage.py）
        reasoning_tokens=_claude_thinking_tokens(resp.usage),
    )
    # stop_reason：max_tokens=截断 / stop_sequence 等（P4）；getattr 防 mock/端点缺字段
    finish_reason = getattr(resp, "stop_reason", "") or ""
    return content, tool_calls, usage, reasoning, finish_reason

def _stream_claude(adapter, messages, tools, capabilities=None,
                   response_format=None, *, reasoning=(), timeout=None,
                   max_retries: int | None = None,
                   cancel_token=None):
    if cancel_token is not None and cancel_token.cancelled:
        return
    client = adapter._stream_client(timeout, max_retries=max_retries)
    # R2 2026-09-16：请求 kwargs 经公共构建（与 _chat_claude 同源）
    kwargs = adapter._kwargs_claude(messages, tools, capabilities,
                                 response_format, stream=True,
                                 reasoning=reasoning, timeout=timeout)
    if cancel_token is not None and cancel_token.cancelled:
        return
    stream = client.messages.create(**kwargs)

    closer = StreamCloser(stream)
    # usage 分散在事件：message_start 基线（input/cache），message_delta 增量（output）
    usage = Usage()
    finish_reason = ""  # 截断感知（P4）：message_delta.stop_reason
    # 2026-08-13（生产就绪）：静默断流检测三协议对齐——claude 流正常
    # 结束必有 message_stop 终态 + message_delta.stop_reason（此前只在
    # compatible 检测——无 message_stop = 连接意外关闭；无 stop_reason
    # = 端点异常完成——两者都可能让部分回答被当完整入库）
    stop_seen = False
    content_produced = False
    # 工具调用暂存（input_json_delta 增量累积；stop 时完整）
    # 并行工具支持：按 tool_use id 索引（此前单槽 pending 会被并行
    # content_block_start 覆盖丢失——P2 修复）
    pending: dict[str, dict] = {}
    try:
        for event in iter_sdk_stream(
                stream, closer, cancel_token,
                thread_name="llm-stream-claude"):
            # 取消即时中断：取消后不再消费/产出任何事件（不伪造成 error/done）
            if cancel_token is not None and cancel_token.cancelled:
                return
            etype = event.type
            if etype == "message_start":
                base = event.message.usage
                # 2026-08-17（D1 修复——与非流式同语义统一）：Anthropic
                # input_tokens 不含缓存——统一"总输入"口径（input =
                # API.input + read + creation；miss = API.input + creation
                # ——creation 同价归入非缓存读取组；恒等 input == read +
                # miss 成立）。or 0：端点可能返回 null（如 mimo claude）
                _t_in, _c_read, _c_miss, _c_creation = _normalize_anthropic_usage(base)
                usage.input_tokens = _t_in
                usage.cache_read_tokens = _c_read
                usage.cache_miss_tokens = _c_miss
                usage.cache_write_tokens = _c_creation  # 写缓存档分列（预留）
            elif etype == "content_block_start":
                block = event.content_block
                if block.type == "tool_use":
                    content_produced = True
                    pending[block.id] = {"id": block.id, "name": block.name, "arguments": ""}
            elif etype == "content_block_delta":
                delta = event.delta
                if delta.type == "thinking_delta":
                    content_produced = True
                    yield {"type": "reasoning", "delta": delta.thinking}
                elif delta.type == "signature_delta":
                    yield {"type": "reasoning_signature",
                           "thinking_signature": getattr(delta, "signature", "") or None}
                elif delta.type == "text_delta":
                    content_produced = True
                    yield {"type": "text", "delta": delta.text}
                elif delta.type == "input_json_delta":
                    # 按 block 关联的 tool_use（delta 无 id——content_block_start 已建槽，
                    # 取最近建槽未完成者；Anthropic 串行流式通常单工具在途）
                    for p in pending.values():
                        if not p.get("_done"):
                            p["arguments"] += delta.partial_json
                            break
            elif etype == "content_block_stop":
                # 本块结束：匹配最近未完成的槽（content_block_start 顺序对应）
                unfinished = [p for p in pending.values() if not p.get("_done")]
                if unfinished:
                    p = unfinished[0]
                    p["_done"] = True
                    try:
                        p["arguments"] = json.loads(p["arguments"] or "{}")
                    except json.JSONDecodeError:
                        p["arguments"] = {}
                    yield {"type": "tool_call_done", "tool_call": {
                        "id": p["id"], "name": p["name"], "arguments": p["arguments"]}}
            elif etype == "message_delta":
                # Anthropic 官方语义：message_delta.usage 是 **cumulative 累计值**
                # （SDK MessageDeltaUsage 注释："cumulative number of output tokens"）
                # ——必须赋值取最终值；此前 += 在多 delta 端点会重复累加翻倍
                dusage = event.usage
                # 2026-08-17（mimo claude 流式 input 修复——docs/06 实测
                # 陈旧）：官方语义 delta 的 input 侧与 message_start 基线
                # **一致（冗余）**；但 mimo 端点**实测**（2026-08-17 直连
                # SDK 打印）message_start.input_tokens=0——真实 input/
                # cache_read 只在 message_delta 返回（{input:57,
                # cache_read:192}——非流式同请求 input=249 对照一致）。
                # 补收：delta 提供非零 input 侧值则覆盖基线（官方端点
                # delta 与 start 一致——覆盖无害；mimo 端点 delta 才是
                # 真实值——此前 input 恒 0：成本/ctx 低估）
                _d_in = getattr(dusage, "input_tokens", None) or 0
                if _d_in:
                    _t_in, _d_read, _d_miss, _d_creation = \
                        _normalize_anthropic_usage(dusage)
                    usage.input_tokens = _t_in
                    usage.cache_read_tokens = _d_read
                    usage.cache_miss_tokens = _d_miss
                    usage.cache_write_tokens = _d_creation  # 写缓存档分列（预留）
                usage.output_tokens = dusage.output_tokens
                thinking = _claude_thinking_tokens(dusage)
                if thinking:
                    usage.reasoning_tokens = thinking
                # 截断感知（P4）：stop_reason（max_tokens=截断）
                # 双位置兼容：官方 Anthropic 在 delta.stop_reason（子对象）；
                # MiMo 兼容端点放顶层 event.stop_reason（实测 2026-08-02 raw）——
                # SDK 按官方 schema 解析会丢弃顶层字段
                stop_reason = getattr(event, "stop_reason", None)
                if not stop_reason:
                    d = getattr(event, "delta", None)
                    stop_reason = getattr(d, "stop_reason", None) if d is not None else None
                finish_reason = stop_reason or finish_reason
            elif etype == "message_stop":
                stop_seen = True
                # 完成标记校验（2026-08-13）：claude 正常完成必带 stop_reason——
                # 缺省 = 端点异常（有内容产出时判 error；空回复放行——
                # 与 compatible 的"空回复放行"判定对齐）
                if not finish_reason and content_produced:
                    yield {"type": "error", "delta": "Stream ended without "
                                                     "stop_reason (abnormal completion)"}
                    return
                yield {"type": "done", "usage": usage, "finish_reason": finish_reason}
    finally:
        if cancel_token is None or not cancel_token.cancelled:
            closer.close()
    if cancel_token is not None and cancel_token.cancelled:
        return
    # 静默断流检测（2026-08-13）：流自然结束但无 message_stop 终态——
    # 有内容产出判 error；空回复放行
    if not stop_seen and content_produced:
        yield {"type": "error", "delta": "Stream ended unexpectedly "
                                         "(no message_stop — connection closed early)"}
        return

def _messages_to_claude_format(adapter, messages, capabilities=None, *,
                               reasoning=()):
    """将 OpenAI 兼容消息转换为 Claude 格式。

    设计原理（参考 Kilo anthropic-messages.ts）：
    - assistant 消息的 tool_calls 必须转换为 content 数组中的
      tool_use block（{"type": "tool_use", "id", "name", "input"}），
      否则 tool_result 引用的 tool_use_id 没有对应调用，API 返回 400
    - reasoning_content（兼容协议字段）转换为 thinking block，
      Claude 在 thinking 模式下以此回传推理内容
    - tool 消息转换为 user 消息中的 tool_result block
    - 媒体：仅标准 image 块（实测：音频/视频任何块格式均被端点静默忽略，
      必须门控占位——见 llm/media.py 实测矩阵）

    Args:
        messages: OpenAI 兼容消息列表
        capabilities: 模型能力（媒体门控）

    Returns:
        (system_text, claude_messages) 元组
    """
    system = ""
    claude_messages: list[dict] = []
    tool_results: list[dict] = []  # 连续 tool 消息累积（并行工具合并）
    #: 协议中立旁路：assistant 相对序号 → [(text, signature)]
    reasoning_by_ord = {a.assistant_ordinal: a.blocks for a in (reasoning or ())}
    assistant_ordinal = 0
    for m in messages:
        role = m.get("role")
        # 非 tool 消息前 flush 累积的 tool_result（保持 tool_result 紧跟 tool_use 的顺序）
        if role != "tool" and tool_results:
            claude_messages.append({"role": "user", "content": tool_results})
            tool_results = []
        content = m.get("content", "")
        if role == "system":
            system = content
        elif role == "user":
            claude_messages.append({"role": "user",
                                    "content": adapter._prepare_content(content, capabilities)})
        elif role == "assistant":
            blocks: list[dict] = []
            # 官方严格模式：thinking 块存在则 signature 必填；无签名块省略。
            # signature 只来自协议中立的 reasoning 旁路，不从 messages 读取。
            for rb in reasoning_by_ord.get(assistant_ordinal, ()):
                sig = (rb.signature or "").strip()
                if sig:
                    blocks.append({
                        "type": "thinking",
                        "thinking": rb.text or "",
                        "signature": sig,
                    })
            assistant_ordinal += 1
            if content:
                blocks.append({"type": "text", "text": content})
            for tc in m.get("tool_calls") or []:
                fn = tc.get("function", {})
                args = fn.get("arguments", "{}")
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except json.JSONDecodeError:
                        args = {}
                blocks.append({
                    "type": "tool_use",
                    "id": tc.get("id", ""),
                    "name": fn.get("name", ""),
                    "input": args,
                })
            if blocks:
                claude_messages.append({"role": "assistant", "content": blocks})
        elif role == "tool":
            # 并行工具约束（Anthropic 官方）：tool_result 必须合并到 tool_use
            # 之后的**单个 user 消息**（多 tool_result 为同一消息的 content 数组）；
            # 逐条独立 user 消息在官方端点会 400。实现：合并连续 tool 消息。
            tool_results.append({"type": "tool_result",
                                 "tool_use_id": m.get("tool_call_id", ""),
                                 "content": content})
    # 连续 tool 消息合并（并行工具场景）
    if tool_results:
        claude_messages.append({"role": "user", "content": tool_results})
    return system, claude_messages

def _tools_to_claude_format(adapter, tools):
    """工具定义 → Claude 格式（name + description + input_schema）。"""
    out = []
    for tool in tools:
        fn = tool.get("function", {})
        out.append({
            "name": fn.get("name", ""),
            "description": fn.get("description", ""),
            "input_schema": fn.get("parameters", {}),
        })
    return out


@register_protocol("claude")
class ClaudeStrategy:
    name = "claude"
    extra_body_in_kwargs = True
    extensions_to_kwargs = True

    @staticmethod
    def chat(adapter, messages, tools=None, capabilities=None, format=None, *, max_tokens=None):
        return _chat_claude(adapter, messages, tools, capabilities, format, max_tokens=max_tokens)

    @staticmethod
    def stream(adapter, messages, tools=None, capabilities=None, response_format=None,
               *, reasoning=(), timeout=None, max_retries=None,
               cancel_token=None):
        return _stream_claude(adapter, messages, tools, capabilities,
                              response_format, reasoning=reasoning,
                              timeout=timeout, max_retries=max_retries,
                              cancel_token=cancel_token)

    @staticmethod
    def text_block(adapter, text):
        return {"type": "text", "text": text}

    @staticmethod
    def create_client(adapter):
        import anthropic
        return anthropic.Anthropic(api_key=adapter.api_key, base_url=adapter.base_url,
                                   timeout=adapter.timeout, max_retries=adapter.max_retries,
                                   default_headers=(None if adapter.headers_render is not None
                                                    else (adapter.headers or None)))

    @staticmethod
    def on_init(adapter):
        if adapter.max_output_tokens is None:
            import warnings as _warnings
            _warnings.warn(
                f"[输出上限] 模型 {adapter.model!r} 未配置 max_output_tokens"
                "（[models.<模型>].max_output_tokens 与能力表均未给出该值）"
                "——claude 协议 max_tokens 回退到常量 "
                f"{_CLAUDE_FALLBACK_MAX_TOKENS}（非该模型官方输出上限）"
                "，请按模型官方值显式配置。",
                RuntimeWarning, stacklevel=3)

    @staticmethod
    def bindings():
        return {
            "_kwargs_claude": _kwargs_claude,
            "_chat_claude": _chat_claude,
            "_stream_claude": _stream_claude,
            "_messages_to_claude_format": _messages_to_claude_format,
            "_tools_to_claude_format": _tools_to_claude_format,
        }
