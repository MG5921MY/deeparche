"""
输入历史产品 API（workspace-scoped；2026-12-06）。

渠道（CLI / WebUI / 服务）只经本 API 或 `ProductRuntime` 的同名方法消费；
不直接读 `<work_dir>/.deeparche/input_history`，不暴露文件路径。
实现单源：`product/orch/input_history.InputHistoryService`。

已有硬上限（非无界集合）：`[display].input_history_max`（默认 200 条）与
`[display].input_history_max_bytes`（默认 1MB）；`limit` 只取最近 N 条，
不引入第二份存储，不做 cursor 分页。
"""

from __future__ import annotations

from deeparche.product.orch.input_history import (
    DEFAULT_INPUT_HISTORY_LOCK_TIMEOUT,
    InputHistoryError,
    InputHistoryService,
)

__all__ = ["InputHistoryAPI", "InputHistoryError"]


class InputHistoryAPI:
    """工作区输入历史 API（路径/读写/上限/原子性由编排服务负责）。"""

    def __init__(self, work_dir: str, *, max_entries: int = 200,
                 max_bytes: int = 1048576,
                 lock_timeout: float = DEFAULT_INPUT_HISTORY_LOCK_TIMEOUT) -> None:
        self._service = InputHistoryService(
            work_dir, max_entries=max_entries, max_bytes=max_bytes,
            lock_timeout=lock_timeout)

    def input_history(self, *, limit: int | None = None) -> list[str]:
        """读取当前工作区输入历史（最近 `limit` 条；None = 全部）。"""
        if limit is not None:
            if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
                raise ValueError(
                    f"limit 必须是 >= 0 的整数或 None，实际 {limit!r}")
        return self._service.load(limit=limit)

    @property
    def max_entries(self) -> int:
        """输入历史条数硬上限（`BoundedView.bound` 单源）。"""
        return int(self._service.max_entries)

    def record_input_history(self, text: str) -> None:
        """记录一条输入历史（空字符串忽略；不写 session/EventLog）。"""
        if not isinstance(text, str):
            raise TypeError(f"text 必须是 str，实际 {type(text).__name__}")
        self._service.append(text)

    def clear_input_history(self) -> None:
        """清空当前工作区输入历史。"""
        self._service.clear()
