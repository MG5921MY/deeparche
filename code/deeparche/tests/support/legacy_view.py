"""旧 messages→Turn 视图算法（测试夹具，2026-10-21 Phase 1 搬离生产）。

生产代码只认 EventLog 投影；本文件仅供历史回归/夹具使用。
"""

from __future__ import annotations

from deeparche.core.compaction import COMPACTION_FIELD, COMPACTION_KIND
from deeparche.core.types import Part, Turn, parse_tool_arguments


def _messages_to_turns(messages: list[dict]) -> list[Turn]:
    """消息列表 → Turn 列表（完整结构保留，用于 context 重建）。

    必须与发给 LLM 的消息字节一致，才能保证后续请求的前缀缓存命中
    （简化重建会丢 tool_calls 结构 → 缓存失效）。

    与 core/context.ContextManager.build_messages 的输出互逆（近似）：
    - user        → Turn(role="user", [text])
    - assistant   → Turn(role="assistant", [reasoning?, text?, tool_call?...])
    - tool        → Turn(role="tool", [tool_result])

    参数：
        messages: 消息列表（LLM 消息格式：content/reasoning_content/tool_calls/tool_call_id）

    返回：
        Turn 列表（可直接赋给 context.turns）
    """
    turns = []
    for message in messages:
        role = message.get("role")
        if role == "user":
            turns.append(Turn(
                role="user",
                kind=(COMPACTION_KIND if message.get(COMPACTION_FIELD)
                      else None),
                parts=[Part(type="text", text=message.get("content") or "")],
            ))
        elif role == "assistant":
            parts = []
            # 推理内容键**单源** `reasoning_content`（落盘与出网一致）——
            # 此前 `or message.get("thinking")` 是旧键兼容，已按"开发期不做兼容"
            # 清除（2026-10-18 可见性审计：无生产者）
            reasoning = message.get("reasoning_content")
            if reasoning:
                parts.append(Part(type="reasoning", text=reasoning))
            content = message.get("content")
            if content:
                parts.append(Part(type="text", text=content))
            for call in message.get("tool_calls") or []:
                fn = call.get("function", {})
                parts.append(Part(
                    type="tool_call",
                    tool_call_id=call.get("id", ""),
                    tool_name=fn.get("name", ""),
                    tool_arguments=parse_tool_arguments(fn.get("arguments", "{}")),
                ))
            # 空 assistant（取消/失败残留——stopped=True 等）不入重建：
            # API 要求 content 或 tool_calls 至少其一（仅 reasoning 亦非法）
            has_text = any(p.type == "text" and p.text for p in parts)
            has_call = any(p.type == "tool_call" for p in parts)
            if not has_text and not has_call:
                continue
            turn = Turn(role="assistant", parts=parts)
            turns.append(turn)
        elif role == "tool":
            turns.append(Turn(
                role="tool",
                parts=[Part(
                    type="tool_result",
                    tool_call_id=message.get("tool_call_id", ""),
                    tool_name=message.get("name", ""),
                    tool_result=message.get("content") or "",
                )],
            ))
        # 非协议 role（**产品级存储记录**——如命令审计）不进模型视图：
        # 底座不解释 role 词表（词表属产品）。**兜底在出网边界**——
        # `core/context.build_messages` 对未映射的 Turn.role 直接报错。
    return turns


def _nearest_compaction_index(messages: list[dict], before: int) -> int | None:
    """在 `messages[:before]` 中向前找最近压缩摘要消息的索引。

    压缩发生时摘要消息落盘（带 typed `compaction` 字段）——视图重建据此
    保留最近摘要（视图 = 摘要 + 其后段——字节与当时一致 ⇒ 缓存复用）。

    Args:
        messages: 消息日志（存储——完整历史）
        before: 搜索上界（不含——截断索引）

    Returns:
        索引；无标记返回 None
    """
    for i in range(before - 1, -1, -1):
        if isinstance(messages[i], dict) and messages[i].get(COMPACTION_FIELD):
            return i
    return None


def _build_view_turns(messages: list[dict], point: int) -> list[Turn]:
    """构建**压缩视图**（存储恒全量、视图按压缩点截断——单源）。

    规则：从 `point` 向前找最近压缩标记——找到 ⇒ 视图 =
    `[标记] + pinned + 标记之前 tail_count 条 + 标记之后全部`；无标记 ⇒
    完整截断 `messages[:point]`。摘要消息本身不可再截（它代表之前全部——防御）。

    调用方（**同一实现**，不得各自重建）：
    - `/sessions resume`（`orch/resume.rebuild_core`——压缩后重启视图不回弹）
    - `/revert`（`product/orch/actions/revert`——回滚到压缩后场景缓存不失效）
    - 展示/渲染（经产品 re-export）

    Args:
        messages: 消息日志（存储——完整历史）
        point: 视图截断索引（可见消息数）

    Returns:
        视图 turns（**仅测试夹具**——不进入 Context 投影）
    """
    idx = _nearest_compaction_index(messages, point)
    if idx is None or idx >= point:
        return _messages_to_turns(messages[:point])
    # D2（2026-10-18）：pinned 不再以**副本**存在消息流里（副本无判别位 ⇒
    # 渲染重复）；改为随标记的结构化字段携带 ⇒ 在此**装配**：
    # `[标记] + pinned + 标记**之后**的消息`。
    #
    # **锚点 = 标记自身在消息流里的位置**（2026-10-19 根本修复——阶段 2）。
    # 为什么不再用 `tail_start` 字段：该字段是**视图坐标**（`other_turns` 的
    # 下标，排除 system、排除标记），而本函数在**消息流坐标**里切片；两个
    # 坐标系只在"1 Turn ↔ 1 message 且两流同步"时才重合 ⇒ 恒有偏差
    # （实测：标记数 = 偏差量；轮次进行中更完全不可比——守卫曾因此误伤中止）。
    #
    # 而**标记位置本身就是锚点**——前提是它落在**真实压缩点**。该前提由
    # 「存储流产生即写」保证（2026-10-19 阶段 1：`StreamSession` 写穿
    # `messages_log`，user 消息插在回合起点，工具消息产生即写）⇒ 标记的
    # append 位置 = 压缩真实发生点。
    #
    # **tail = 标记之前最近 `tail_count` 条 + 标记之后的全部**。
    # 为什么"之前"：压缩在**上下文过大时**发生，逐字保留的 recent 是
    # **压缩点之前**那几轮（压缩那一刻之后尚无内容）；会话随后继续增长，
    # 新消息落在标记之后 ⇒ 必须一并保留。两侧都取 ⇒
    # 视图 == 压缩后的实时视图（`/sessions resume` 不回弹）。
    # 锚点用**绝对位置 + 回数**（不再用视图坐标）⇒ 免疫顺序差与后续增长。
    marker = messages[idx]
    field = marker.get(COMPACTION_FIELD) or {}
    pinned = [m for m in (field.get("pinned") or []) if isinstance(m, dict)]
    tail_count = max(0, int(field.get("tail_count") or 0))
    before = [m for m in messages[max(0, idx - tail_count):idx]
              if isinstance(m, dict) and not m.get(COMPACTION_FIELD)]
    after = [m for m in messages[idx + 1:point]
             if isinstance(m, dict) and not m.get(COMPACTION_FIELD)]
    return (_messages_to_turns([marker])
            + _messages_to_turns(pinned)
            + _messages_to_turns(before)
            + _messages_to_turns(after))
