"""
展示事件协议（2026-08-05——api 层：展示无关的"展示就绪事件"）。

理论来源（.tmp/参考项目 kilo/mimo）：展示层只消费规范化事件——kilo 的
Text.Delta / Tool.Called / Tool.Success / Tool.Failed（含状态机），mimo 的
message.part.delta。本模块是 deeparche 的进程内等价物：

    core.loop.run_stream（原始 StreamEvent）
        → api.stream.StreamSession（规范化：过滤/计时/消息收集——2026-08-19
    注释修正）
        → DisplayEvent（本模块——展示就绪事件）
        → 展示层（cli/tui）消费渲染

设计原则：
- DisplayEvent 是展示层唯一的事件契约——CLI/TUI 不直接依赖 core 事件细节
- duration_ms（工具执行耗时）由 AgentLoop 统一测量——展示层零重复；
  first_chunk（正文首块）由 api 层计算
- 事件内容一律视为不可信（渲染安全契约——见 api/contract.py）：
  模型文本/工具参数/工具结果可能含终端转义、markup 特殊字符——展示层
  必须按自身渲染器规则处理（CLI ANSI 原样安全；TUI markup 需转义）
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


# 事件类型常量（与 core.StreamEvent 对齐——术语约束见 ARCHITECTURE.md）
TYPE_REASONING = "reasoning"        # 推理内容（增量）
TYPE_REASONING_END = "reasoning_end"  # 思考段结束（无 delta——展示层收起思考块；
                                      # 2026-08-15 四层审计 P2：自 stream.py 迁入
                                      # ——全部类型常量单一权威定义于本表）
TYPE_TEXT = "text"                  # 正文内容（增量）
TYPE_TOOL_CALL = "tool_call"        # 工具调用开始
TYPE_TOOL_RESULT = "tool_result"    # 工具结果（完整）
TYPE_CONFIRM_REQUEST = "confirm_request"  # 安全审批请求
TYPE_COMPACTION = "compaction"  # 上下文压缩（2026-08-17 C1——delta=
    # "start"/"end" 成对——展示层 spinner("压缩上下文…")；事件流通道——
    # 不落 system/user 消息——缓存红线零触碰）
TYPE_DONE = "done"                  # 回合完成
TYPE_ERROR = "error"                # 回合错误
TYPE_TOOL_RESULT_REWRITE = "tool_result_rewrite"  # 崩溃回收改写（批1 2026-09-21
    # 补常量——此前 stream.py 内联字符串；用户提示由内核 warn 承载，展示层
    # 只同步消息日志，不重复渲染）
TYPE_WARN = "warn"                  # 非致命警告（B2 2026-09-12——事件分级：
    # max_turns 提前量等"提醒"不再混入 error；消费方可分级处理/展示）
TYPE_STEP_READY = "step_ready"      # 单个 LLM step 就绪（G1-G3 2026-12-13）：
    # assistant 事件 durable 后发出——只带 step 引用 + 该次调用 usage，
    # 不含 cost/pricing；本事件不承载成本真源


@dataclass
class DisplayEvent:
    """展示就绪事件（api 层规范化产物——展示层唯一消费契约）。

    Attributes:
        type: 事件类型（TYPE_* 常量）
        delta: reasoning/text 增量文本
        tool_name: 工具名（tool_call/tool_result）
        tool_arguments: 工具参数（dict——展示层自行序列化显示）
        tool_call_id: 工具调用 id（关联 call/result）
        tool_result: 工具结果全文
        tool_status: 工具状态（"ok" | "error"）
        error_code: 结构化工具错误码（core/errors.py 五码（含 TOOL_CANCELLED——2026-08-19）——机器路由/
            审计旁路；空 = 无码；不进模型消息字节）
        duration_ms: 工具执行耗时毫秒（AgentLoop 统一 execution 测量；
            未实际执行为 None——不再由端到端 timer 冒充）
        content: done 事件的最终内容
        usage: done 事件的 token 统计 / step_ready 的单次 API 调用 usage
        cost: done 事件的成本投影（step_ready 恒为 None——本事件不承载成本）
        step_id: step_ready 的 step 标识（``assistant_event_id:step_index``）
        step_index: step_ready 在 assistant 事件 step_usages 中的下标
        assistant_event_id: step_ready 引用的已 durable assistant 事件 id
        turn_id: step_ready 的终态 assistant event_id（中间/未终态为 None）
        reason: confirm_request 的系统判定原因
        request_id: confirm_request 的审批 ticket id（R5 2026-12-09——事件身份
            透传：与 loop/bus 终态同一 ticket；展示层据此走总线，禁止用展示
            字符串反查待批）
        args_hash: confirm_request 的参数哈希（同上——审批身份的一部分）
        first_chunk: text 首块标记（展示层 lstrip 用——对齐 CLI 语义）
        extra: 预留扩展（展示层附加信息——避免改协议）
    """

    type: str
    delta: str = ""
    tool_name: str = ""
    tool_arguments: dict | None = None
    tool_call_id: str = ""
    tool_result: str = ""
    tool_status: str = ""
    error_code: str = ""
    duration_ms: int | None = None
    content: str = ""
    usage: Any = None
    cost: Any = None
    step_id: str = ""
    step_index: int | None = None
    assistant_event_id: str = ""
    turn_id: str | None = None
    reason: str = ""
    request_id: str = ""
    args_hash: str = ""
    first_chunk: bool = False
    extra: dict = field(default_factory=dict)


def _plain_dict(value: Any) -> dict:
    return dict(value) if isinstance(value, dict) else {}


def ephemeral_from_event(ev: Any) -> tuple[str, dict] | None:
    """core StreamEvent / DisplayEvent → live feed ephemeral 唯一映射。

    同时兼容父路径 DisplayEvent 与 child 原始 core StreamEvent；父输出保持
    既有字段/值（text 的 first_chunk 仅源具备该属性时输出，reasoning_end
    仅由 DisplayEvent 规范化产生）。
    """
    event_type = str(getattr(ev, "type", "") or "")
    if event_type == TYPE_TEXT:
        payload: dict[str, Any] = {
            "delta": str(getattr(ev, "delta", "") or ""),
        }
        if hasattr(ev, "first_chunk"):
            payload["first_chunk"] = bool(
                getattr(ev, "first_chunk", False))
        return "text_delta", payload
    if event_type == TYPE_REASONING:
        return "reasoning_delta", {
            "delta": str(getattr(ev, "delta", "") or ""),
        }
    if event_type == TYPE_REASONING_END:
        if not hasattr(ev, "first_chunk"):
            return None
        return "reasoning_end", {}
    if event_type == TYPE_TOOL_CALL:
        return "tool_progress", {
            "phase": "call",
            "tool_name": str(getattr(ev, "tool_name", "") or ""),
            "tool_call_id": str(getattr(ev, "tool_call_id", "") or ""),
            "tool_arguments": _plain_dict(
                getattr(ev, "tool_arguments", None)),
        }
    if event_type == TYPE_TOOL_RESULT:
        duration = getattr(ev, "duration_ms", None)
        return "tool_progress", {
            "phase": "result",
            "tool_name": str(getattr(ev, "tool_name", "") or ""),
            "tool_call_id": str(getattr(ev, "tool_call_id", "") or ""),
            "tool_result": str(getattr(ev, "tool_result", "") or ""),
            "tool_status": str(getattr(ev, "tool_status", "") or ""),
            "error_code": str(getattr(ev, "error_code", "") or ""),
            "duration_ms": (None if duration is None else int(duration)),
        }
    if event_type == TYPE_CONFIRM_REQUEST:
        return "approval_request", {
            "request_id": str(getattr(ev, "request_id", "") or ""),
            "tool_name": str(getattr(ev, "tool_name", "") or ""),
            "tool_call_id": str(getattr(ev, "tool_call_id", "") or ""),
            "args_hash": str(getattr(ev, "args_hash", "") or ""),
            "reason": str(getattr(ev, "reason", "") or ""),
            "tool_arguments": _plain_dict(
                getattr(ev, "tool_arguments", None)),
        }
    if event_type == TYPE_COMPACTION:
        return "compaction", {
            "stage": str(getattr(ev, "delta", "") or ""),
            "extra": _plain_dict(getattr(ev, "extra", None)),
        }
    if event_type == TYPE_WARN:
        return "warn", {
            "message": str(getattr(ev, "delta", "") or ""),
            "extra": _plain_dict(getattr(ev, "extra", None)),
        }
    if event_type == TYPE_ERROR:
        return "error", {
            "message": str(getattr(ev, "delta", "") or ""),
        }
    if event_type == TYPE_DONE:
        extra = _plain_dict(getattr(ev, "extra", None))
        return "done", {
            "finish_reason": str(
                extra.get("finish_reason")
                or getattr(ev, "finish_reason", "") or ""),
            "abort_reason": str(
                extra.get("abort_reason")
                or getattr(ev, "abort_reason", "") or ""),
        }
    if event_type == TYPE_STEP_READY:
        if hasattr(ev, "step_id"):
            return "step_ready", {
                "step_id": str(getattr(ev, "step_id", "") or ""),
                "step_index": getattr(ev, "step_index", None),
                "assistant_event_id": str(
                    getattr(ev, "assistant_event_id", "") or ""),
                "turn_id": getattr(ev, "turn_id", None),
            }
        extra = _plain_dict(getattr(ev, "extra", None))
        step_index = extra.get("step_index")
        return "step_ready", {
            "step_id": str(extra.get("step_id") or ""),
            "step_index": (int(step_index)
                           if isinstance(step_index, int)
                           and not isinstance(step_index, bool) else None),
            "assistant_event_id": str(
                extra.get("assistant_event_id") or ""),
            "turn_id": (str(extra["turn_id"])
                        if extra.get("turn_id") else None),
        }
    return None
