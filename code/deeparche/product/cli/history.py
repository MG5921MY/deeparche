"""输出历史（product/cli——Phase 4 2026-10-21 由 core.display 迁入）。

设计原理：
- OutputHistory：存储最近的输出条目，支持 /t 转录查看；
- OutputEntry：单个输出记录。

分层：本模块属产品 CLI 面（不再属内核稳定面）；公共导出
`deeparche.OutputHistory` 经 `deeparche/__init__._LAZY` 指向本模块。
"""

from __future__ import annotations

from typing import Any


class OutputEntry:
    """单个输出记录。

    设计原理：
    - 存储单个输出的完整信息
    - 支持预览和完整内容获取
    - 包含元数据（如工具名称）

    使用场景：
    - 存储工具调用结果
    - 存储推理内容
    - 存储助手回复
    """

    def __init__(
        self,
        entry_id: int,
        entry_type: str,
        content: str,
        **metadata: Any
    ) -> None:
        """初始化输出条目。

        Args:
            entry_id: 唯一条目 ID
            entry_type: 条目类型（reasoning/tool_call/tool_result/agent_reply/system）
            content: 条目内容
            **metadata: 额外元数据（如 tool_result 的 name）
        """
        self.entry_id = entry_id
        self.entry_type = entry_type
        self.content = content
        self.lines = content.splitlines()
        self.line_count = len(self.lines)
        self.metadata = metadata

    def preview(self, max_lines: int = 3) -> str:
        """获取预览（前 N 行）。

        Args:
            max_lines: 最大显示行数

        Returns:
            预览文本
        """
        return "\n".join(self.lines[:max_lines])

    def full(self) -> str:
        """获取完整内容。

        Returns:
            完整内容
        """
        return self.content


class OutputHistory:
    """输出历史——存储最近的 N 条输出，支持 /t 转录查看。

    设计原理：
    - 存储最近的输出条目，支持按 ID 和类型查询
    - 超过最大条目限制时删除最旧的条目
    - 支持预览和完整内容获取

    使用示例：
        >>> history = OutputHistory(max_entries=50)
        >>> entry = history.add("tool_result", "file content...", name="file_read")
        >>> print(entry.preview(3))
        >>> print(history.get(0))
    """

    def __init__(self, max_entries: int = 50) -> None:
        """初始化输出历史。

        Args:
            max_entries: 最大保留条目数
        """
        self.entries: list[OutputEntry] = []
        self.max_entries = max_entries
        self._next_id = 0

    def add(self, entry_type: str, content: str, **metadata: Any) -> OutputEntry:
        """添加输出记录。

        Args:
            entry_type: 条目类型
            content: 条目内容
            **metadata: 额外元数据

        Returns:
            创建的条目
        """
        entry = OutputEntry(self._next_id, entry_type, content, **metadata)
        self._next_id += 1
        self.entries.append(entry)
        # 超过限制时删除最旧的条目
        if len(self.entries) > self.max_entries:
            self.entries.pop(0)
        return entry

    def get(self, entry_id: int) -> OutputEntry | None:
        """根据 ID 获取条目。

        Args:
            entry_id: 条目 ID

        Returns:
            条目，如果未找到返回 None
        """
        return next((e for e in self.entries if e.entry_id == entry_id), None)

    def get_last(self, entry_type: str | None = None) -> OutputEntry | None:
        """获取最近的条目。

        Args:
            entry_type: 按条目类型过滤（可选）

        Returns:
            最近的条目，如果未找到返回 None
        """
        for entry in reversed(self.entries):
            if entry_type is None or entry.entry_type == entry_type:
                return entry
        return None

    def get_all(self, entry_type: str | None = None) -> list[OutputEntry]:
        """获取所有条目。

        Args:
            entry_type: 按条目类型过滤（可选）

        Returns:
            条目列表
        """
        if entry_type is None:
            return list(self.entries)
        return [e for e in self.entries if e.entry_type == entry_type]

    def clear(self) -> None:
        """清空所有条目。"""
        self.entries.clear()
        self._next_id = 0
