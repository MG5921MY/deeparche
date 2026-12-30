"""Harness State Access 测试夹具：工具状态落盘。

`.state` 的写入没有公共 API（产品面只读；写语义归工具自己），所以状态
访问测试必须用工具侧同一实现造真实文件。私有依赖收口在这里，`test_*.py`
只依赖本夹具，避免直接导入生产私有模块。
"""

from __future__ import annotations

from pathlib import Path

from deeparche.product.orch.paths import sessions_dir
from deeparche.product.tools._state import (
    StateStoreError,
    ToolStateStore,
    get_tool_state,
    session_state_dir,
    session_tool_state,
)

__all__ = [
    "StateStoreError",
    "ToolStateStore",
    "get_tool_state",
    "session_tool_state",
    "state_dir_for",
    "state_store_for",
]


def state_dir_for(work_dir: str, session_id: str) -> Path:
    """会话 `.state/` 目录（与生产工具同一落点单源）。"""
    return session_state_dir(sessions_dir(work_dir), session_id)


def state_store_for(
    work_dir: str, session_id: str, tool: str = "todo"
) -> ToolStateStore:
    """会话下某工具的 `ToolStateStore`（测试造数用，不改变生产语义）。"""
    return ToolStateStore(state_dir_for(work_dir, session_id), tool=tool)
