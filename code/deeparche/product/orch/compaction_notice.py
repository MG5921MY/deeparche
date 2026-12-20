"""自动压缩 actual attempt → sys_internal start/end（PLAN-000454 T5）。

语义（CONTRACT.md「自动压缩 actual attempt 生命周期」/ DEC-000142 D1/D4）
-----------------------------------------------------------------------
- 只消费 core 的真实压缩尝试事实（`CompactionPolicy.attempt_observer`）：
  start 只在 policy 真正进入摘要时到达；end 由 Loop 在
  `apply_compaction + sys_compaction durable + evict/projection` 全部结束后
  交付。**check 脉冲不经过本模块**——它不是 actual start。
- start/end **立即** append `sys_internal`（`critical=True`）——不排
  `internal_events` 回合边界队列（排队会把 start 延迟到回合结束）。
- 用户可见、模型不可见：`role=internal` 是非协议 role ⇒ 不进模型消息字节；
  不得使用 `system_notice`。
- end 的 status/stage/error_code/context_changed 全部来自 Loop 的真实事务
  结果：apply/persist/projection 失败不得显示成功；成功只引用 durable
  `sys_compaction` 的 event_id，不复制摘要正文。
- 展示：经既有 DisplayEvent 通道（`type="compaction"`，`extra.phase` 标记
  actual start/end）做即时反馈；transcript 的 `sys_internal` 是持久真源
  （T6 读取/恢复）。两者按 operation_id 对应，不重复播报。

本模块是**唯一**产品侧映射点（main loop 与 ProductRuntime 均复用同一实现）；
不新增事件类型、第二队列、第二通知总线。
"""

from __future__ import annotations

import warnings
from collections import deque
from typing import Any, Callable

from deeparche.orch.service.events import TYPE_COMPACTION, DisplayEvent

#: 重复 start/end 去重窗口（operation_id 由 core uuid4 生成；窗口只防重复
#: 回调/重复事件，不是第二真源）。
_DEDUPE_WINDOW = 64

#: 失败原因 → 用户文案（稳定错误码；未知码原样显示，不猜测）。
_FAILURE_REASON = {
    "summary_timeout": "摘要超时",
    "summary_error": "摘要生成失败",
    "apply_error": "应用压缩结果失败",
    "persist_error": "写入压缩结果失败",
    "projection_error": "上下文投影刷新失败",
}


def _attempt_index(attempt: Any) -> int:
    try:
        return int(getattr(attempt, "index", 0) or 0)
    except (TypeError, ValueError):
        return 0


def _start_text(attempt: Any) -> str:
    index = _attempt_index(attempt)
    api_input = getattr(attempt, "api_input", None)
    try:
        max_tokens = int(getattr(attempt, "max_tokens", 0) or 0)
    except (TypeError, ValueError):
        max_tokens = 0
    if isinstance(api_input, int) and not isinstance(api_input, bool) \
            and max_tokens > 0:
        return f"自动压缩开始（#{index}，输入 {api_input}/{max_tokens}）"
    return f"自动压缩开始（#{index}）"


def _failure_reason(stage: str, error_code: str) -> str:
    return (_FAILURE_REASON.get(error_code)
            or _FAILURE_REASON.get(f"{stage}_error" if stage else "")
            or error_code or stage or "未知原因")


def _end_text(attempt: Any, result: Any) -> str:
    index = _attempt_index(attempt)
    status = str(getattr(result, "status", "") or "")
    changed = bool(getattr(result, "context_changed", False))
    if status == "succeeded":
        tail_count = getattr(result, "tail_count", None)
        if isinstance(tail_count, int) and not isinstance(tail_count, bool):
            return f"自动压缩完成（#{index}，保留 {tail_count} 条尾部）"
        return f"自动压缩完成（#{index}）"
    if status == "cancelled":
        suffix = "压缩结果已写入" if changed else "上下文未改动"
        return f"自动压缩已取消（#{index}；{suffix}）"
    if status == "interrupted":
        return f"自动压缩已中断（#{index}；结果未知，按未完成处理）"
    if status == "failed":
        stage = str(getattr(result, "stage", "") or "")
        error_code = str(getattr(result, "error_code", "") or "")
        reason = _failure_reason(stage, error_code)
        if changed:
            return f"自动压缩失败（#{index}；{reason}；压缩结果已写入）"
        return f"自动压缩失败（#{index}；{reason}；上下文未改动）"
    # 未知 status：fail-visible，绝不写"完成"。
    suffix = "压缩结果已写入" if changed else "上下文未改动"
    return f"自动压缩结束（#{index}；状态：{status or 'unknown'}；{suffix}）"


def _start_payload(attempt: Any) -> dict:
    payload: dict[str, Any] = {
        "kind": "compaction",
        "operation_id": str(getattr(attempt, "operation_id", "") or ""),
        "phase": "start",
        "source": "auto",
        "status": "running",
        "started_at": str(getattr(attempt, "started_at", "") or ""),
        "index": _attempt_index(attempt),
        "max_tokens": int(getattr(attempt, "max_tokens", 0) or 0),
        "text": _start_text(attempt),
    }
    api_input = getattr(attempt, "api_input", None)
    if isinstance(api_input, int) and not isinstance(api_input, bool):
        payload["api_input"] = api_input
    return payload


def _end_payload(attempt: Any, result: Any) -> dict:
    payload: dict[str, Any] = {
        "kind": "compaction",
        "operation_id": str(getattr(attempt, "operation_id", "") or ""),
        "phase": "end",
        "source": "auto",
        "status": str(getattr(result, "status", "") or ""),
        "started_at": str(getattr(attempt, "started_at", "") or ""),
        "finished_at": str(getattr(result, "finished_at", "") or ""),
        "duration_ms": int(getattr(result, "duration_ms", 0) or 0),
        "index": _attempt_index(attempt),
        "context_changed": bool(getattr(result, "context_changed", False)),
        "text": _end_text(attempt, result),
    }
    stage = str(getattr(result, "stage", "") or "")
    if stage:
        payload["stage"] = stage
    error_code = str(getattr(result, "error_code", "") or "")
    if error_code:
        payload["error_code"] = error_code
    summary_event_id = getattr(result, "summary_event_id", None)
    if summary_event_id:
        payload["summary_event_id"] = str(summary_event_id)
    tail_count = getattr(result, "tail_count", None)
    if isinstance(tail_count, int) and not isinstance(tail_count, bool):
        payload["tail_count"] = tail_count
    return payload


class CompactionInternalObserver:
    """core actual attempt → `sys_internal`（start/end）+ 即时 DisplayEvent。

    Args:
        context_getter: 返回当前 `ContextManager`（None = 尚未装配）。
        display_getter: 返回当前回合的 DisplayEvent 回调（None = 无展示面）。
        dedupe_window: 重复 start/end 去重窗口（operation_id 数）。
    """

    def __init__(self, *, context_getter: Callable[[], Any],
                 display_getter: Callable[[], Any] | None = None,
                 dedupe_window: int = _DEDUPE_WINDOW) -> None:
        self._context_getter = context_getter
        self._display_getter = display_getter or (lambda: None)
        self._started: deque[str] = deque(maxlen=max(1, dedupe_window))
        self._finished: deque[str] = deque(maxlen=max(1, dedupe_window))

    # ---- observer 钩子（core 已隔离异常；这里再保证通知自身不阻断） ----

    def on_compaction_start(self, attempt: Any) -> None:
        operation_id = str(getattr(attempt, "operation_id", "") or "")
        if operation_id and operation_id in self._started:
            warnings.warn(
                f"[压缩] 重复 start 已忽略（operation_id={operation_id}）",
                RuntimeWarning)
            return
        payload = _start_payload(attempt)
        if not self._append(payload):
            return
        if operation_id:
            self._started.append(operation_id)
        self._display(payload)

    def on_compaction_end(self, attempt: Any, result: Any) -> None:
        operation_id = str(getattr(attempt, "operation_id", "") or "")
        if operation_id and operation_id in self._finished:
            warnings.warn(
                f"[压缩] 重复 end 已忽略（operation_id={operation_id}）",
                RuntimeWarning)
            return
        payload = _end_payload(attempt, result)
        if not self._append(payload):
            return
        if operation_id:
            self._finished.append(operation_id)
        self._display(payload)

    # ---- 内部：立即 durable 写入 + 即时展示（各自隔离） ----

    def _append(self, payload: dict) -> bool:
        try:
            context = self._context_getter()
        except Exception as exc:  # noqa: BLE001 —— 通知失败不得影响压缩
            warnings.warn(
                f"[压缩] 读取 context 失败（sys_internal 未写）: "
                f"{type(exc).__name__}: {exc}", RuntimeWarning)
            return False
        append = getattr(context, "append_control", None)
        if not callable(append):
            warnings.warn(
                "[压缩] 无 context.append_control——sys_internal 未写",
                RuntimeWarning)
            return False
        try:
            append("sys_internal", payload, critical=True)
        except Exception as exc:  # noqa: BLE001 —— 通知失败不得影响压缩
            warnings.warn(
                f"[压缩] sys_internal {payload.get('phase')} 写入失败: "
                f"{type(exc).__name__}: {exc}", RuntimeWarning)
            return False
        return True

    def _display(self, payload: dict) -> None:
        try:
            sink = self._display_getter()
        except Exception:  # noqa: BLE001 —— 展示失败不得影响压缩/落盘
            return
        if not callable(sink):
            return
        extra = {
            "phase": payload.get("phase"),
            "operation_id": payload.get("operation_id"),
            "status": payload.get("status"),
            "source": payload.get("source"),
            "text": payload.get("text"),
        }
        if "context_changed" in payload:
            extra["context_changed"] = payload["context_changed"]
        try:
            sink(DisplayEvent(
                type=TYPE_COMPACTION,
                delta=str(payload.get("phase") or ""),
                extra=extra))
        except Exception as exc:  # noqa: BLE001 —— 展示失败不得影响压缩
            warnings.warn(
                f"[压缩] actual {payload.get('phase')} 展示失败: "
                f"{type(exc).__name__}: {exc}", RuntimeWarning)


def bind_compaction_notice(loop: Any, observer: Any) -> bool:
    """把产品 observer 接到 loop（唯一接线点；缺能力 = False 可见降级）。"""
    setter = getattr(loop, "set_compaction_observer", None)
    if not callable(setter):
        return False
    setter(observer)
    return True


__all__ = ["CompactionInternalObserver", "bind_compaction_notice"]
