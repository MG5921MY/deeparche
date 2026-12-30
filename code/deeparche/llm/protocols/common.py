"""协议公共转换（Phase 2 2026-10-21）。"""

from __future__ import annotations

import json
import threading
import warnings
from typing import Any, Callable, Iterator, Mapping

from deeparche.core.turn_token import iter_with_cancel
from deeparche.llm import adapter as _adapter

media_block = _adapter.media_block
placeholder = _adapter.placeholder
parse_compatible_usage = _adapter.parse_compatible_usage
parse_responses_usage = _adapter.parse_responses_usage
_normalize_anthropic_usage = _adapter._normalize_anthropic_usage
_claude_thinking_tokens = _adapter._claude_thinking_tokens
extract_json = _adapter.extract_json
Usage = _adapter.Usage
_SAMPLING_WIRE = _adapter._SAMPLING_WIRE
_CLAUDE_FALLBACK_MAX_TOKENS = _adapter._CLAUDE_FALLBACK_MAX_TOKENS


class StreamCloser:
    """SDK 流幂等关闭器（取消回调/finally 并发共用；失败可见不抛出）。"""

    __slots__ = ("_stream", "_lock", "_closed")

    def __init__(self, stream: Any) -> None:
        self._stream = stream
        self._lock = threading.Lock()
        self._closed = False

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            stream = self._stream
        close = getattr(stream, "close", None)
        if callable(close):
            try:
                close()
            except Exception as exc:  # noqa: BLE001 —— close 失败按既有 warning 口径可见
                warnings.warn(
                    f"[llm] stream close failed: {type(exc).__name__}: {exc}",
                    RuntimeWarning)


def bind_cancel_close(cancel_token: Any | None,
                      closer: StreamCloser) -> int:
    """在取消源注册底层流主动 close；返回监听器句柄（0 = 已取消/无源）。

    回调派发由 TurnToken 异步执行，流 close 永不落在 cancel 调用方关键路径。
    """
    if cancel_token is None:
        return 0

    def _on_cancel(_reason: str) -> None:
        closer.close()

    return cancel_token.add_cancel_callback(_on_cancel)


def _raw_stream_items(stream: Any) -> Iterator[Any]:
    """手动迭代 SDK 流（不用 yield from 委派 close，避免重复/阻塞 close）。"""
    it = iter(stream)
    while True:
        try:
            item = next(it)
        except StopIteration:
            return
        yield item


def iter_sdk_stream(stream: Any, closer: StreamCloser,
                    cancel_token: Any | None = None, *,
                    thread_name: str = "llm-sdk-stream"):
    """迭代 SDK 原始流：取消竞态 + 主动 close（幂等、非阻塞取消关键路径）。

    - cancel_token 为 None：同步迭代（既有语义）；
    - 有 token：注册取消回调主动 close，经 `iter_with_cancel` 竞态取下一
      事件（取消唤醒立即返回，不等读超时/非合作 provider）；取消时不在消费
      线程同步 close（交给异步回调线程），正常/提前关闭时幂等 close。
    """
    handle = bind_cancel_close(cancel_token, closer)
    try:
        if cancel_token is None:
            yield from _raw_stream_items(stream)
        else:
            yield from iter_with_cancel(
                _raw_stream_items(stream), cancel_token,
                thread_name=f"{thread_name}-reader")
    finally:
        if handle:
            try:
                cancel_token.remove_cancel_callback(handle)
            except Exception:  # noqa: BLE001 —— 清理失败不掩盖取消/原异常
                pass
        if cancel_token is None or not cancel_token.cancelled:
            closer.close()


def iter_with_close(stream: Any) -> Iterator[Any]:
    """包装 SDK 流：提前退出（超时/取消/调用方 close）时关闭传输连接。

    保留既有公共形参；内部统一幂等 StreamCloser（close 失败可见）。
    """
    closer = StreamCloser(stream)
    try:
        yield from _raw_stream_items(stream)
    finally:
        closer.close()


def _merge_prompt_cache(adapter, kwargs: dict) -> None:
    """OpenAI 显式缓存配置并入请求（2026-08-18 P3——官方 breakpoint
    透传——11 文档第 6 节校监）。

    prompt_cache_options 是 Responses/Chat 的**顶层参数**——SDK 2.52
    无类型——extra_body 透传（先例：thinking 就是 extra_body 通道——
    _merge_sampling 同款冲突检测）。消息块级 breakpoint 由
    _messages_to_responses_input/_prepare_messages 处理（P3b）。

    规则：与既有 extra_body 键冲突 → ValueError（显式——不静默覆盖）；
    默认 None（adapter.prompt_cache 空）→ 零行为变化（MiMo/DeepSeek 端点
    不传——未知字段不冒险）。

    Args:
        kwargs: 请求 kwargs（就地合并）
    """
    if not adapter.prompt_cache:
        return
    options = adapter.prompt_cache.get("options")
    if not options:
        return
    body = dict(kwargs.get("extra_body") or {})
    if "prompt_cache_options" in body:
        raise ValueError("prompt_cache_options 与既有 extra_body 键冲突")
    body["prompt_cache_options"] = options
    kwargs["extra_body"] = body

def _merge_request_extensions(adapter, kwargs: dict) -> None:
    """把供应商 `request_extensions` 合并进请求（2026-10-21 affinity）。

    - compatible/responses：合并进 `kwargs["extra_body"]`（SDK 合并到
      HTTP body 顶层；不进入 messages/tools 字节）；
    - claude：直接合并进 kwargs 顶层（与框架键冲突 → 显式报错）；
    - 保留键/重复键冲突 → `ValueError`（不静默覆盖）；
    - 无扩展 = 请求字节与旧版完全一致。
    """
    if not adapter.request_extensions:
        return
    if adapter.request_extensions_render is not None:
        ext = adapter.request_extensions_render(dict(adapter.request_extensions))
    else:
        ext = dict(adapter.request_extensions)
    for key, value in ext.items():
        if key in adapter._REQUEST_EXTENSION_RESERVED:
            raise ValueError(
                f"request_extensions 键 {key!r} 与框架保留字段冲突"
                f"（允许: 顶层附加字段，禁止覆盖 model/messages/tools/stream）")
        if adapter._strategy.extensions_to_kwargs:
            if key in kwargs:
                raise ValueError(
                    f"request_extensions 键 {key!r} 与框架已设置参数冲突（claude）")
            kwargs[key] = value
        else:
            body = dict(kwargs.get("extra_body") or {})
            if key in body:
                raise ValueError(
                    f"request_extensions 键 {key!r} 与既有 extra_body 键冲突")
            body[key] = value
            kwargs["extra_body"] = body

def _merge_sampling(adapter, kwargs: dict) -> None:
    """把采样配置并入请求 kwargs（协议矩阵 + extra 透传 + 冲突检测）。

    规则：
    1. 标准参数：仅发送本协议支持的键（_SAMPLING_WIRE）；None=不发送
    2. extra_kwargs：直接合并进 kwargs——**不得覆盖框架已设置的键**
       （模型/messages/stream/tools/thinking/max_tokens/已设标准采样）
    3. extra_body：openai 协议合并进 kwargs["extra_body"]（与框架既有
       extra_body 键冲突 → 报错）；claude 无 extra_body 概念——键直接
       合并进 kwargs（同样冲突检测）
    4. 冲突 = ValueError（显式）——静默覆盖/丢弃都是配置错误不可见

    缓存红线：全部请求级参数——不进消息字节。
    """
    s = adapter.sampling
    # 1. 标准参数（协议矩阵）
    for key in _SAMPLING_WIRE.get(adapter.protocol, ()):
        val = getattr(s, key)
        if val is not None:
            kwargs[key] = val
    reserved = set(kwargs.keys())
    # 2. extra_kwargs（覆盖框架键 = 冲突）
    for k, v in (s.extra_kwargs or {}).items():
        if k in reserved:
            raise ValueError(
                f"extra_kwargs 键 {k!r} 与框架已设置参数冲突"
                f"（框架键: {sorted(reserved)}）——请改用标准参数字段")
        kwargs[k] = v
    # 3. extra_body（openai 合并进 extra_body；claude 直接进 kwargs）
    for k, v in (s.extra_body or {}).items():
        if adapter._strategy.extra_body_in_kwargs:
            if k in reserved or k in kwargs:
                raise ValueError(
                    f"extra_body 键 {k!r} 与框架已设置参数冲突（claude）")
            kwargs[k] = v
        else:
            body = dict(kwargs.get("extra_body") or {})
            if k in body:
                raise ValueError(
                    f"extra_body 键 {k!r} 与框架 extra_body 键冲突"
                    f"（如 thinking 配置——请勿覆盖）")
            body[k] = v
            kwargs["extra_body"] = body

def _prepare_content(adapter, content, capabilities):
    """将消息 content 预处理为协议块数组（str 原样返回——零回归）。

    内部格式 → 协议格式：
    - {"type": "media", ...} → media_block() 真块；能力不足 → 占位文本块
    - {"type": "text", "text": ...} → 协议文本块（responses 需 input_text）
    - 其他 dict → 原样透传（安全）
    """
    if not isinstance(content, list):
        return content
    prepared: list[dict] = []
    for item in content:
        if not isinstance(item, dict):
            prepared.append(item)
            continue
        if item.get("type") == "media":
            block = media_block(item, adapter.protocol, capabilities)
            if block is not None:
                prepared.append(block)
            else:
                # 占位是文本——任何协议/模型均安全（参考 DeepSeek 官方占位行为）
                prepared.append(adapter._text_block(placeholder(item)))
        elif item.get("type") == "text":
            prepared.append(adapter._text_block(item.get("text", "")))
        else:
            prepared.append(item)
    return prepared

def _prepare_messages(adapter, messages, capabilities) -> list[dict]:
    """整条消息列表预处理（仅 user 消息 content 可能含媒体；其余原样）。"""
    out = []
    for m in messages:
        if m.get("role") == "user":
            out.append({**m, "content": adapter._prepare_content(m.get("content", ""), capabilities)})
        else:
            out.append(m)
    return out
