"""responses 协议策略（Phase 2 2026-10-21）。"""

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


def _kwargs_responses(adapter, messages, tools, capabilities,
                      response_format, *, stream: bool,
                      max_tokens: int | None = None,
                      timeout: float | None = None) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "model": adapter.model,
        "input": adapter._messages_to_responses_input(messages, capabilities),
        "stream": stream,
    }
    if timeout is not None:
        # CMP-2B：per-request inactivity read timeout（httpx per-read 重置）
        kwargs["timeout"] = float(timeout)
    if adapter.thinking.enabled and adapter.thinking.effort:
        kwargs["reasoning"] = {"effort": adapter.thinking.effort}
    if max_tokens is not None:
        kwargs["max_output_tokens"] = max_tokens
    elif adapter.max_output_tokens:
        kwargs["max_output_tokens"] = adapter.max_output_tokens
    if tools:
        kwargs["tools"] = adapter._tools_to_responses_format(tools)
    # 结构化输出（2026-08-03）：responses API 的 text.format（SDK 2.x 支持
    # json_schema/json_object）；端点不支持会抛错——调用方捕获降级
    if response_format:
        kwargs["text"] = {"format": response_format}
    adapter._merge_prompt_cache(kwargs)
    adapter._merge_sampling(kwargs)
    adapter._merge_request_extensions(kwargs)
    adapter._merge_request_headers(kwargs)
    return kwargs

def _chat_responses(adapter, messages, tools, capabilities=None,
                    response_format=None, *, max_tokens=None):
    client = adapter._sdk()
    # R2 2026-09-16：请求 kwargs 经公共构建（与 _stream_responses 同源）
    kwargs = adapter._kwargs_responses(messages, tools, capabilities,
                                    response_format, stream=False,
                                    max_tokens=max_tokens)

    resp = client.responses.create(**kwargs)

    content = ""
    tool_calls = []
    reasoning = ""
    for item in resp.output:
        if item.type == "message":
            for c in item.content:
                if c.type == "output_text":
                    content += c.text
        elif item.type == "function_call":
            try:
                args = json.loads(item.arguments or "{}")
            except json.JSONDecodeError:
                args = {}
            tool_calls.append({"id": item.call_id, "name": item.name, "arguments": args})
        elif item.type == "reasoning":
            for c in item.content:
                # 2026-08-13（第四轮审计 P2）：SDK 2.52.0 实测
                # ResponseReasoningItem.Content.type = "reasoning_text"
                # （此前判 "output_text"——推理恒为空——compaction 摘要/
                # 标题/agent-new 推理回传全丢）。兼容两种类型名。
                if c.type in ("reasoning_text", "output_text"):
                    reasoning += c.text
    usage = parse_responses_usage(resp.usage.model_dump() if resp.usage else {})
    # 状态检查（P5）：failed → 提示错误；incomplete → 截断原因（P4）；getattr 防 mock/缺字段
    finish_reason = ""
    status = getattr(resp, "status", "") or ""
    if status == "failed":
        finish_reason = "error"
        if not content:
            err = getattr(resp, "error", None) or ""
            content = f"[responses 状态 failed：{err or '未知错误'}]"
    elif status == "incomplete":
        details = getattr(resp, "incomplete_details", None) or {}
        reason = details.get("reason", "") if isinstance(details, dict) else ""
        finish_reason = reason or "length"
    return content, tool_calls, usage, reasoning, finish_reason

def _stream_responses(adapter, messages, tools, capabilities=None,
                      response_format=None, *, timeout=None,
                      max_retries: int | None = None,
                      cancel_token=None):
    if cancel_token is not None and cancel_token.cancelled:
        return
    client = adapter._stream_client(timeout, max_retries=max_retries)
    # R2 2026-09-16：请求 kwargs 经公共构建（与 _chat_responses 同源）
    kwargs = adapter._kwargs_responses(messages, tools, capabilities,
                                    response_format, stream=True,
                                    timeout=timeout)
    if cancel_token is not None and cancel_token.cancelled:
        return
    stream = client.responses.create(**kwargs)

    closer = StreamCloser(stream)
    finish_reason = ""
    # 2026-08-13（生产就绪）：静默断流检测三协议对齐——responses 流
    # 正常结束必以 response.completed/incomplete 终态收尾（此前只在
    # compatible 检测；responses 无终态 = 连接意外关闭，部分回答
    # 会被当完整入库且零提示）
    terminal_seen = False
    content_produced = False
    try:
        for event in iter_sdk_stream(
                stream, closer, cancel_token,
                thread_name="llm-stream-responses"):
            # 取消即时中断：取消后不再消费/产出任何事件（不伪造成 error/done）
            if cancel_token is not None and cancel_token.cancelled:
                return
            etype = event.type
            if etype == "response.output_text.delta":
                content_produced = True
                yield {"type": "text", "delta": event.delta}
            elif etype in ("response.reasoning_summary_text.delta", "response.reasoning_text.delta"):
                content_produced = True
                yield {"type": "reasoning", "delta": event.delta}
            elif etype == "response.output_item.done":
                item = event.item
                if item.type == "function_call":
                    content_produced = True
                    try:
                        args = json.loads(item.arguments or "{}")
                    except json.JSONDecodeError:
                        args = {}
                    yield {"type": "tool_call_done", "tool_call": {
                        "id": item.call_id, "name": item.name, "arguments": args}}
            elif etype in ("response.completed", "response.incomplete"):
                terminal_seen = True
                # 终态事件（completed / incomplete 都携带 usage——对齐 kilocode
                # TERMINAL_TYPES 与 MiMo-Code isResponseFinishedChunk）：
                # 截断时（max_output_tokens 触发）终态是 response.incomplete，
                # 此前只处理 completed → deepseek/mimo 流式 usage 丢失（实测 2026-08-02）
                # openai SDK 2.x：usage 嵌套在 event.response.usage
                # （兼容部分端点直接放 event.usage）
                usage_data = getattr(event, "usage", None)
                if usage_data is None:
                    resp = getattr(event, "response", None)
                    usage_data = getattr(resp, "usage", None) if resp is not None else None
                usage = parse_responses_usage(usage_data.model_dump() if usage_data else {})
                # 截断原因（P4）：incomplete_details.reason（max_output_tokens/content_filter）
                resp_obj = getattr(event, "response", None)
                if resp_obj is not None:
                    details = getattr(resp_obj, "incomplete_details", None)
                    if details is not None:
                        finish_reason = getattr(details, "reason", "") or ""
                if etype == "response.incomplete" and not finish_reason:
                    finish_reason = "length"
                yield {"type": "done", "usage": usage, "finish_reason": finish_reason}
    finally:
        if cancel_token is None or not cancel_token.cancelled:
            closer.close()
    if cancel_token is not None and cancel_token.cancelled:
        return
    # 静默断流检测（2026-08-13）：流自然结束但无终态事件——有内容产出
    # 判 error（部分回答不入库）；空回复放行（与 compatible 判定对齐）
    if not terminal_seen and content_produced:
        yield {"type": "error", "delta": "Stream ended unexpectedly "
                                         "(no terminal response event — connection closed early)"}
        return

def _messages_to_responses_input(adapter, messages, capabilities=None):
    """将消息转换为 Responses API 输入格式。

    设计原理（参考 Kilo llm.ts + MiMo-Code reasoning 回传审计）：
    - Responses API 的输入是无状态 items 数组：
      assistant 工具调用是 {"type": "function_call", "call_id", "name", "arguments"}，
      工具结果是 {"type": "function_call_output", "call_id", "output"}，
      与 Chat 格式（tool_calls / tool 消息）不同——必须转换
    - 推理内容必须回传（无状态模式下 reasoning item 必须随每轮请求回传，
      否则多轮推理会话报错）——参考 MiMo-Code gpt-5-empty-output-and-reasoning-roundtrip 审计
    - 兼容格式的顶层 tool_calls / tool_call_id 字段在 Responses API 中无效
    - 媒体：仅标准 input_image 支持（实测：其他块类型 400 拒绝，门控占位）

    Args:
        messages: OpenAI 兼容消息列表
        capabilities: 模型能力（媒体门控）

    Returns:
        Responses API input 列表
    """
    result: list[dict] = []
    # 2026-08-18（P3b——system 块级 breakpoint）：官方 prompt-caching 要求
    # breakpoint 挂在内容块（input_text）上——顶层 instructions 不能挂
    # （400——官方文档）。启用时 system 消息构造为 input_text 块 +
    # prompt_cache_breakpoint（explicit）——system 稳定 → 前缀命中保持。
    # 默认关闭（breakpoints.system False）——MiMo/DeepSeek 不传（未知行为）
    sys_bp = bool(adapter.prompt_cache and adapter.prompt_cache.get("breakpoints", {}).get("system"))
    for m in messages:
        role = m.get("role")
        content = m.get("content", "")
        if role == "system":
            if sys_bp:
                result.append({"role": "system", "content": [
                    {"type": "input_text", "text": content,
                     "prompt_cache_breakpoint": {"mode": "explicit"}}]})
            else:
                result.append({"role": "system", "content": content})
        elif role == "user":
            result.append({"role": "user",
                           "content": adapter._prepare_content(content, capabilities)})
        elif role == "assistant":
            tool_calls = m.get("tool_calls") or []
            if not tool_calls and not m.get("reasoning_content"):
                # 防御：空 assistant 消息跳过（严格端点可能拒绝空消息）
                if content:
                    result.append({"role": "assistant", "content": content})
                continue
            # 推理内容回传（无状态模式下必须携带）——键单源
            # `reasoning_content`（旧键 `thinking` 兼容已清除，2026-10-18）
            reasoning = m.get("reasoning_content") or ""
            if reasoning:
                # 官方块类型：reasoning_text（ResponseReasoningItem.Content.type——
                # openai SDK response_reasoning_item.py 源码；此前误用 output_text）
                result.append({
                    "type": "reasoning",
                    "summary": [],
                    "content": [{"type": "reasoning_text", "text": reasoning}],
                })
            if content:
                result.append({"role": "assistant", "content": content})
            # 工具调用转为 function_call item
            for tc in tool_calls:
                fn = tc.get("function", {})
                args = fn.get("arguments", "{}")
                if isinstance(args, dict):
                    args = json.dumps(args, ensure_ascii=False)
                result.append({
                    "type": "function_call",
                    "call_id": tc.get("id", ""),
                    "name": fn.get("name", ""),
                    "arguments": args,
                })
        elif role == "tool":
            result.append({
                "type": "function_call_output",
                "call_id": m.get("tool_call_id", ""),
                "output": content,
            })
    return result

def _tools_to_responses_format(adapter, tools):
    """工具定义 → Responses API 格式（name + description + parameters）。"""
    out = []
    for tool in tools:
        fn = tool.get("function", {})
        out.append({
            "type": "function",
            "name": fn.get("name", ""),
            "description": fn.get("description", ""),
            "parameters": fn.get("parameters", {}),
        })
    return out

def _text_block(adapter, text: str) -> dict:
    """文本 → 协议文本块（responses 端点只认 input_text，其他协议认 text）。"""
    if adapter.protocol == "responses":
        return {"type": "input_text", "text": text}
    return {"type": "text", "text": text}


@register_protocol("responses")
class ResponsesStrategy:
    name = "responses"
    extra_body_in_kwargs = False
    extensions_to_kwargs = False

    @staticmethod
    def chat(adapter, messages, tools=None, capabilities=None, format=None, *, max_tokens=None):
        return _chat_responses(adapter, messages, tools, capabilities, format, max_tokens=max_tokens)

    @staticmethod
    def stream(adapter, messages, tools=None, capabilities=None, response_format=None,
               *, reasoning=(), timeout=None, max_retries=None,
               cancel_token=None):
        return _stream_responses(adapter, messages, tools, capabilities,
                                 response_format, timeout=timeout,
                                 max_retries=max_retries,
                                 cancel_token=cancel_token)

    @staticmethod
    def text_block(adapter, text):
        return {"type": "input_text", "text": text}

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
            "_kwargs_responses": _kwargs_responses,
            "_chat_responses": _chat_responses,
            "_stream_responses": _stream_responses,
            "_messages_to_responses_input": _messages_to_responses_input,
            "_tools_to_responses_format": _tools_to_responses_format,
        }
