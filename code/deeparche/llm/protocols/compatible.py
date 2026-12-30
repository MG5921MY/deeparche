"""compatible 协议策略（Phase 2 2026-10-21）。"""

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


def _normalize_chat_messages(messages: list[dict]) -> list[dict]:
    """Chat 严格 content 形状归一化（复制 assistant 消息，不改调用方）。

    - 无 tool_calls/function_call：content is None -> ""（保留 ""）；
    - 有 tool_calls/function_call：空 content -> None（标准工具形状）；
    - reasoning_content / refusal 等其余键原样保留。
    """
    out: list[dict] = []
    for m in messages:
        if m.get("role") != "assistant":
            out.append(m)
            continue
        msg = dict(m)
        content = msg.get("content")
        if msg.get("tool_calls") or msg.get("function_call"):
            if not content:
                msg["content"] = None
        elif content is None:
            msg["content"] = ""
        out.append(msg)
    return out


def _kwargs_compatible(adapter, messages, tools, capabilities,
                       response_format, *, stream: bool,
                       max_tokens: int | None = None,
                       timeout: float | None = None) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "model": adapter.model,
        "messages": _normalize_chat_messages(
            adapter._prepare_messages(messages, capabilities)),
        "stream": stream,
        # 深度思考（DeepSeek/MiMo 官方 OpenAI 格式）：
        # 开关 thinking.type 显式 enabled/disabled（官方默认开启——必须显式 disabled 才能关闭）；
        # 深度 reasoning_effort 字符串直传（Codex 透传语义）；budget_tokens 是 Anthropic 参数不发送
        "extra_body": {"thinking": {"type": "enabled" if adapter.thinking.enabled else "disabled"}},
    }
    if timeout is not None:
        # CMP-2B：per-request inactivity read timeout（httpx per-read 重置）
        kwargs["timeout"] = float(timeout)
    if stream:
        kwargs["stream_options"] = {"include_usage": True}
    if adapter.thinking.enabled and adapter.thinking.effort:
        kwargs["reasoning_effort"] = adapter.thinking.effort
    if max_tokens is not None:
        kwargs["max_tokens"] = max_tokens
    elif adapter.max_output_tokens:
        kwargs["max_tokens"] = adapter.max_output_tokens
    if tools:
        kwargs["tools"] = tools
    # 结构化输出（2026-08-03）：response_format 透传——端点支持 json_schema 则
    # 服务端强制（OpenAI 官方）；仅支持 json_object 时无 schema 校验（部分降级）；
    # 不支持的端点会抛错——由调用方捕获并降级
    if response_format:
        kwargs["response_format"] = response_format
    adapter._merge_prompt_cache(kwargs)
    adapter._merge_sampling(kwargs)
    adapter._merge_request_extensions(kwargs)
    adapter._merge_request_headers(kwargs)
    return kwargs

def _chat_compatible(adapter, messages, tools, capabilities=None,
                     response_format=None, *, max_tokens=None):
    client = adapter._sdk()
    # R2 2026-09-16：请求 kwargs 经公共构建（与 _stream_compatible 同源）
    kwargs = adapter._kwargs_compatible(messages, tools, capabilities,
                                     response_format, stream=False,
                                     max_tokens=max_tokens)

    resp = client.chat.completions.create(**kwargs)

    message = resp.choices[0].message
    content = message.content or ""
    reasoning = getattr(message, "reasoning_content", None) or ""
    tool_calls = []
    for tc in (message.tool_calls or []):
        args_raw = tc.function.arguments or "{}"
        try:
            args = json.loads(args_raw)
        except json.JSONDecodeError:
            args = {}
        tool_calls.append({"id": tc.id, "name": tc.function.name, "arguments": args})
    usage = parse_compatible_usage(resp.usage.model_dump() if resp.usage else {})
    # finish_reason：length=截断 / content_filter=内容过滤——调用方提示（P4）
    finish_reason = getattr(resp.choices[0], "finish_reason", None) or ""
    return content, tool_calls, usage, reasoning, finish_reason

def _stream_compatible(adapter, messages, tools, capabilities=None, response_format=None,
                       *, timeout: float | None = None,
                       max_retries: int | None = None,
                       cancel_token=None):
    if cancel_token is not None and cancel_token.cancelled:
        return
    client = adapter._stream_client(timeout, max_retries=max_retries)
    # R2 2026-09-16：请求 kwargs 经公共构建（与 _chat_compatible 同源——
    # 差异仅 stream=True + stream_options）
    kwargs = adapter._kwargs_compatible(messages, tools, capabilities,
                                     response_format, stream=True,
                                     timeout=timeout)
    if cancel_token is not None and cancel_token.cancelled:
        return
    stream = client.chat.completions.create(**kwargs)

    closer = StreamCloser(stream)
    usage = None
    finish_reason = ""
    text_produced = False
    reasoning_produced = False
    tool_produced = False
    try:
        for chunk in iter_sdk_stream(
                stream, closer, cancel_token,
                thread_name="llm-stream-compatible"):
            # 取消即时中断：取消后不再消费/产出任何事件（不伪造成 error/done）
            if cancel_token is not None and cancel_token.cancelled:
                return
            # usage 收取（对齐 kilocode mapUsage：任意 chunk 带 usage 即取）：
            # - OpenAI 标准：独立尾块（choices=[]，include_usage）
            # - DeepSeek：finish_reason 块（choices 非空 + usage 同块——实测 2026-08-02）
            #   此前只在 not chunk.choices 分支收取 → deepseek usage 丢失
            if chunk.usage:
                usage = parse_compatible_usage(chunk.usage.model_dump())
            if not chunk.choices:
                # 流尾 usage 块（choices=[]）
                continue
            choice = chunk.choices[0]
            if getattr(choice, "finish_reason", None):
                finish_reason = choice.finish_reason  # 截断感知（P4/P6）
            delta = choice.delta
            if delta.content:
                text_produced = True
                yield {"type": "text", "delta": delta.content}
            reasoning = getattr(delta, "reasoning_content", None)
            if reasoning:
                reasoning_produced = True
                yield {"type": "reasoning", "delta": reasoning}
            for tc in (delta.tool_calls or []):
                tool_produced = True
                fn = tc.function or {}
                yield {
                    "type": "tool_call_delta",
                    "index": tc.index or 0,
                    "id": tc.id,
                    "name": fn.name,
                    "arguments": fn.arguments,
                }
    finally:
        # 取消时 close 已由异步取消回调执行（不阻塞关键路径）；正常/提前
        # 关闭由 iter_sdk_stream 幂等 close。
        if cancel_token is None or not cancel_token.cancelled:
            closer.close()
    if cancel_token is not None and cancel_token.cancelled:
        return
    # 流结束统一发 done（finish_reason 块先于 usage 块到达——必须等流尾）
    # 2026-08-05（第三轮审计 P1）：静默断流检测——SDK 连接正常关闭但无
    # [DONE]/finish_reason（真实高频故障——openai SDK 迭代正常结束不抛异常）
    # 此前无条件产 done——部分回答被当完整入库 + 无任何提示。
    # 判定：有内容产出（text/reasoning/tool_call）却无 finish_reason =
    # 流意外结束（OpenAI 规范正常结束必带 finish_reason）；空回复放行。
    if not finish_reason and (text_produced or reasoning_produced or tool_produced):
        yield {"type": "error", "delta": "Stream ended unexpectedly "
                                         "(no finish_reason — connection closed early)"}
        return
    yield {"type": "done", "usage": usage, "finish_reason": finish_reason}


@register_protocol("compatible")
class CompatibleStrategy:
    name = "compatible"
    extra_body_in_kwargs = False
    extensions_to_kwargs = False

    @staticmethod
    def chat(adapter, messages, tools=None, capabilities=None, format=None, *, max_tokens=None):
        return _chat_compatible(adapter, messages, tools, capabilities, format, max_tokens=max_tokens)

    @staticmethod
    def stream(adapter, messages, tools=None, capabilities=None, response_format=None,
               *, reasoning=(), timeout=None, max_retries=None,
               cancel_token=None):
        return _stream_compatible(adapter, messages, tools, capabilities,
                                  response_format, timeout=timeout,
                                  max_retries=max_retries,
                                  cancel_token=cancel_token)

    @staticmethod
    def text_block(adapter, text):
        return {"type": "text", "text": text}

    @staticmethod
    def create_client(adapter):
        from openai import OpenAI
        return OpenAI(api_key=adapter.api_key, base_url=adapter.base_url,
                      timeout=adapter.timeout, max_retries=adapter.max_retries,
                      default_headers=(None if adapter.headers_render is not None
                                       else (adapter.headers or None)))

    @staticmethod
    def bindings():
        return {
            "_kwargs_compatible": _kwargs_compatible,
            "_chat_compatible": _chat_compatible,
            "_stream_compatible": _stream_compatible,
        }
