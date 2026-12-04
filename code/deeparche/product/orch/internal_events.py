"""内部事件通道（**用户可见、模型不可见**——2026-10-17）。

为什么需要（两条显式原则）
--------------------------
- **P1 模型可见 ⇒ 用户必须可见**：不允许"模型看得到、用户看不到"（隐含设计）；
- **P2 用户可见 ⇏ 模型可见**：标题、审批结果、命令审计属**给用户看的**一类，
  与"给模型看的"（系统通知）是**两条显式通道**。

问题：这类事件的产生点常常**拿不到** `messages_log`——`auto_title` 在**后台
线程**、`audited_decision` 有 **10 个调用面**（CLI / api / feishu / model_calls
/ 子代理）。若在产生点直接落盘，就得把 `messages_log` 穿透全部产生点
（**多条实现**风险，正是要避免的）。

⇒ 采用项目**既有**模式（同族先例：`capabilities.take_notices` / 热重载"探测
实时、应用挂边界"）：**产生点排队 → 回合边界统一落盘 + 展示**。

职责边界
--------
本模块只做**排队/取走**（线程安全）；落盘与渲染由 `flush_turn_boundary`
（已有 `messages_log` 的**单点**）与展示层负责。
"""

from __future__ import annotations

import threading
from typing import Any

_LOCK = threading.Lock()
_PENDING: list[dict] = []


def queue(kind: str, text: str, **extra: Any) -> None:
    """排队一条内部事件（任意线程 / 任意面可调——**零 plumbing**）。

    Args:
        kind: 事件类别（`title` / `approval` / …——取值域见
            `product.orch.roles.INTERNAL_KINDS`）
        text: 展示正文（一行摘要；明细归展示层 `verbose` 档）
        extra: 附加结构化字段（并入落盘记录——便于事后精确断言）
    """
    entry: dict[str, Any] = {"kind": str(kind or ""), "text": str(text or "")}
    entry.update(extra)
    with _LOCK:
        _PENDING.append(entry)


def drain() -> list[dict]:
    """取走并清空（**回合边界唯一消费点**——取走即清空，不重复通知）。"""
    with _LOCK:
        out = list(_PENDING)
        _PENDING.clear()
    return out


__all__ = ["queue", "drain"]
