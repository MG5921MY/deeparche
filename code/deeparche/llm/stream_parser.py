"""
SSE 解析公共 helper 模块

本模块提供 LLM 层共用的解析辅助函数（唯一真实实现）。

设计说明：
- 三协议（compatible / responses / claude）的**流式解析在 llm/client.py 逐块实现**
  （增量累积 + 事件产出），本模块只提供共用 helper：
  - get_nested：嵌套字典安全取值（client.py / adapter.py 使用）
  - parse_compatible_usage：usage 数据解析（OpenAI 风格 + DeepSeek 缓存字段）
  - parse_responses_usage：responses 协议 usage 解析（adapter.py 使用）
- 历史版本曾在此实现批量流式解析（parse_*_stream），与 client.py 形成两套并行
  逻辑且无调用者（死代码），2026-07-31 已删除——三协议支持不受影响
"""

from __future__ import annotations

from typing import Any

from deeparche.core.types import StreamEvent, Usage


def get_nested(data: dict, keys: list[str], default=None):
    """安全获取嵌套字典值。

    设计原理：
    - 沿键路径逐层取值
    - 任一层不是 dict 或值为 None 时返回默认值

    Args:
        data: 字典数据
        keys: 键路径
        default: 默认值

    Returns:
        嵌套值或默认值
    """
    current = data
    for key in keys:
        if not isinstance(current, dict):
            return default
        current = current.get(key)
        if current is None:
            return default
    return current


def parse_compatible_usage(usage_data: dict) -> Usage:
    """解析 OpenAI 兼容协议的 usage 数据。

    设计原理：
    - 兼容多种 API 的缓存字段命名：
      - OpenAI: prompt_tokens_details.cached_tokens
      - DeepSeek: prompt_cache_hit_tokens / prompt_cache_miss_tokens
    - 未提供缓存字段时回退：prompt_tokens 全部算作未命中

    Args:
        usage_data: API 返回的 usage 字典

    Returns:
        Usage 实例
    """
    if not usage_data:
        return Usage()

    prompt = usage_data.get("prompt_tokens", 0)
    cached = get_nested(usage_data, ["prompt_tokens_details", "cached_tokens"], 0)
    if cached == 0:
        cached = usage_data.get("prompt_cache_hit_tokens", 0)
    cache_miss = usage_data.get("prompt_cache_miss_tokens", 0)
    if cache_miss == 0 and prompt > 0:
        cache_miss = max(0, prompt - cached)

    return Usage(
        input_tokens=prompt,
        output_tokens=usage_data.get("completion_tokens", 0),
        reasoning_tokens=get_nested(usage_data, ["completion_tokens_details", "reasoning_tokens"], 0),
        cache_read_tokens=cached,
        cache_miss_tokens=cache_miss,
        # 多模态 Token 明细（MiMo 官方字段：image_tokens/audio_tokens/video_tokens）
        image_tokens=get_nested(usage_data, ["prompt_tokens_details", "image_tokens"], 0),
        audio_tokens=get_nested(usage_data, ["prompt_tokens_details", "audio_tokens"], 0),
        video_tokens=get_nested(usage_data, ["prompt_tokens_details", "video_tokens"], 0),
    )


def parse_responses_usage(usage_data: dict) -> Usage:
    """解析 OpenAI Responses API 的 usage 数据。

    设计原理：
    - Responses 官方字段：input_tokens / output_tokens / total_tokens
      （input_tokens_details.cached_tokens / output_tokens_details.reasoning_tokens）
    - 兼容回退 Chat 格式字段（部分 Responses 兼容端点仍返回
      prompt_tokens / completion_tokens）——两者都覆盖，成本计算不丢

    Args:
        usage_data: API 返回的 usage 字典

    Returns:
        Usage 实例
    """
    if not usage_data:
        return Usage()

    # Responses 官方字段优先，回退 Chat 字段（兼容端点）
    prompt = usage_data.get("input_tokens") or usage_data.get("prompt_tokens", 0)
    output = usage_data.get("output_tokens") or usage_data.get("completion_tokens", 0)
    cached = get_nested(usage_data, ["input_tokens_details", "cached_tokens"], 0)
    if cached == 0:
        cached = get_nested(usage_data, ["prompt_tokens_details", "cached_tokens"], 0)
    if cached == 0:
        cached = usage_data.get("prompt_cache_hit_tokens", 0)
    reasoning = get_nested(usage_data, ["output_tokens_details", "reasoning_tokens"], 0)
    if reasoning == 0:
        reasoning = get_nested(usage_data, ["completion_tokens_details", "reasoning_tokens"], 0)

    return Usage(
        input_tokens=prompt,
        output_tokens=output,
        reasoning_tokens=reasoning,
        cache_read_tokens=cached,
        cache_miss_tokens=max(0, prompt - cached),
        # 多模态 Token 明细（Responses 风格 input_tokens_details / Chat 风格 prompt_tokens_details 双覆盖）
        image_tokens=get_nested(usage_data, ["input_tokens_details", "image_tokens"], 0)
        or get_nested(usage_data, ["prompt_tokens_details", "image_tokens"], 0),
        audio_tokens=get_nested(usage_data, ["input_tokens_details", "audio_tokens"], 0)
        or get_nested(usage_data, ["prompt_tokens_details", "audio_tokens"], 0),
        video_tokens=get_nested(usage_data, ["input_tokens_details", "video_tokens"], 0)
        or get_nested(usage_data, ["prompt_tokens_details", "video_tokens"], 0),
    )
