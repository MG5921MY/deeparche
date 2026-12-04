"""
Agent 输出的流式过滤器模块

本模块提供流式内容的过滤器：
- EnvDetailsFilter：过滤 IDE 注入中的 <environment_details> 标签

设计原理：
- 流式过滤：支持增量输入，实时过滤
- 标签过滤：过滤特定标签及其内容
- 缓冲机制：处理跨增量标签边界

使用场景：
- 过滤 IDE 注入的环境详情
- 清理 LLM 输出中的敏感信息
- 显示层预处理

注意事项：
- 必须在流结束时调用 flush() 输出剩余缓冲内容
- 只在检测到标签前缀时缓冲，无最小长度要求
"""

from __future__ import annotations


class EnvDetailsFilter:
    """<environment_details> 标签和内容的流式过滤器。

    设计原理：
    - 放置在内核层，所有显示层（CLI/WebUI/API）都可以复用
    - 避免重复实现
    - 正确实现：只在检测到标签前缀时缓冲，无最小长度要求
    - 必须在流结束时调用 flush() 输出剩余缓冲内容

    使用场景：
    - 过滤 IDE 注入的环境详情
    - 清理 LLM 输出中的敏感信息
    """

    OPEN_TAG = "<environment_details>"
    CLOSE_TAG = "</environment_details>"

    def __init__(self) -> None:
        """初始化过滤器。"""
        self._buffer = ""
        self._inside = False

    def feed(self, delta: str) -> str | None:
        """输入增量文本，返回过滤后的文本（或 None）。

        设计原理：
        - 处理跨增量标签边界
        - 在标签内部时查找结束标签
        - 在标签外部时查找开始标签

        Args:
            delta: 输入文本片段

        Returns:
            过滤后的文本，如果全部被过滤返回 None
        """
        self._buffer += delta
        result = ""

        while self._buffer:
            if self._inside:
                # 在标签内部：查找结束标签
                end_idx = self._buffer.find(self.CLOSE_TAG)
                if end_idx == -1:
                    # 保留可能的结束标签部分
                    close_len = len(self.CLOSE_TAG)
                    if len(self._buffer) >= close_len:
                        self._buffer = self._buffer[-(close_len - 1):]
                    return result if result else None
                else:
                    # 找到结束标签，跳过它并继续
                    self._buffer = self._buffer[end_idx + len(self.CLOSE_TAG):]
                    self._inside = False
            else:
                # 在标签外部：查找开始标签
                start_idx = self._buffer.find(self.OPEN_TAG)
                if start_idx == -1:
                    # 未找到开始标签，检查末尾是否有部分标签
                    tag = self.OPEN_TAG
                    for i in range(min(len(tag) - 1, len(self._buffer)), 0, -1):
                        if tag.startswith(self._buffer[-i:]):
                            result += self._buffer[:-i]
                            self._buffer = self._buffer[-i:]
                            return result if result else None
                    # 无部分标签，输出所有内容
                    result += self._buffer
                    self._buffer = ""
                else:
                    # 找到开始标签，输出之前的内容并跳过标签
                    result += self._buffer[:start_idx]
                    self._buffer = self._buffer[start_idx + len(self.OPEN_TAG):]
                    self._inside = True

        return result if result else None

    def flush(self) -> str | None:
        """在流结束时调用——输出剩余缓冲内容。

        Returns:
            剩余内容，如果没有返回 None
        """
        if not self._buffer:
            return None
        out = self._buffer
        self._buffer = ""
        self._inside = False
        return out if out else None
