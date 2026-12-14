"""审批确认的**申请方来源**单源透传（2026-12-09 DEC-000126 D2 收缩）。

背景：`on_approval(info: ApprovalInfo)` 已携带确认身份（`request_id`/
`args_hash`/`session_id`/`call_id`）——展示层不再需要线程局部身份，
也不得用展示字符串反查。剩余唯一用途是子代理审批 tick 的**展示来源
标签**（"第 N 个 agent…"）：`run_pending_tick` 在同步回调前挂起，
`product/api/runtime.py::_make_decider` 读取后并入 `ApprovalInfo.source`。

本模块只传递展示字段，不改变审批协议、不复制审批状态、不产生终态。
"""

from __future__ import annotations

import threading

_LOCAL = threading.local()


def set_source(source: str) -> None:
    """挂起"本条确认的申请方"标签（子代理 tick 在回调前写入）。"""
    _LOCAL.source = str(source or "")


def take_source() -> str:
    """取走并清空挂起来源（单次使用——避免泄漏到下一条确认）。"""
    src = str(getattr(_LOCAL, "source", "") or "")
    _LOCAL.source = ""
    return src


def clear() -> None:
    """清除当前线程挂起来源（测试/异常收尾用）。"""
    _LOCAL.source = ""


__all__ = ["set_source", "take_source", "clear"]
