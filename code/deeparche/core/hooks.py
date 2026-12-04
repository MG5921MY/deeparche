"""
钩子系统，用于可观测性和控制

本模块提供 Agent 执行过程中的钩子系统，支持可观测性和控制流。

设计原理：
- 钩子系统：在关键生命周期点插入自定义逻辑
- 控制流：通过异常控制执行流程（跳过工具执行、跳过 LLM 调用、中止运行）
- 可观测性：监控和记录执行过程

核心组件：
- HookContext：传递给钩子方法的上下文
- AgentHook：钩子协议，包含生命周期方法
- NoOpHook：空钩子实现
- 钩子异常：SkipToolExecution、SkipLLMCall、HookAbortRun

使用场景：
- 监控 Agent 执行过程
- 修改消息和参数
- 控制执行流程
- 错误处理和回退

注意事项：
- 钩子方法返回 None 使用原始值，返回非 None 替换
- 抛出异常控制执行流程
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass
class HookContext:
    """钩子上下文——传递给每个钩子方法。

    属性：
        turn: 当前轮次号
        metadata: 额外元数据
    """
    turn: int = 0
    metadata: dict[str, Any] | None = None


class SkipToolExecution(Exception):
    """钩子抛出此异常以跳过工具执行，直接返回给定结果。

    属性：
        result: 要返回的结果
    """
    def __init__(self, result: str) -> None:
        """初始化异常。

        Args:
            result: 代替执行工具返回的结果
        """
        super().__init__("Tool execution skipped")
        self.result = result


class SkipLLMCall(Exception):
    """钩子抛出此异常以跳过 LLM 调用，直接返回给定内容。

    属性：
        content: 要返回的内容
    """
    def __init__(self, content: str) -> None:
        """初始化异常。

        Args:
            content: 代替调用 LLM 返回的内容
        """
        super().__init__("LLM call skipped by hook")
        self.content = content


class HookAbortRun(Exception):
    """钩子抛出此异常以终止整个运行。

    属性：
        终止原因（继承自 Exception）
    """
    def __init__(self, reason: str) -> None:
        """初始化异常。

        Args:
            reason: 中止原因
        """
        super().__init__(reason)


class AgentHook:
    """钩子协议——覆盖所需方法。

    设计原理：
    - 所有方法返回 None 使用原始值，返回非 None 替换
    - 抛出 SkipToolExecution/SkipLLMCall/HookAbortRun 控制执行流程

    生命周期方法：
    - before_llm_call: LLM 调用前
    - after_llm_call: LLM 调用后
    - before_tool_call: 工具执行前
    - after_tool_call: 工具执行后
    - on_llm_error: LLM 调用错误
    - on_tool_error: 工具执行错误
    """

    def before_llm_call(
        self,
        ctx: HookContext,
        messages: list[dict]
    ) -> list[dict] | None:
        """LLM 调用前。

        Args:
            ctx: 钩子上下文
            messages: 要发送的消息

        Returns:
            修改后的消息，None 使用原始消息
        """
        return None

    def after_llm_call(
        self,
        ctx: HookContext,
        messages: list[dict],
        content: str
    ) -> str | None:
        """LLM 调用后。

        Args:
            ctx: 钩子上下文
            messages: 已发送的消息
            content: 响应内容

        Returns:
            修改后的内容，None 使用原始内容
        """
        return None

    def before_tool_call(
        self,
        ctx: HookContext,
        name: str,
        arguments: dict
    ) -> tuple[str, dict] | None:
        """工具执行前。

        Args:
            ctx: 钩子上下文
            name: 工具名称
            arguments: 工具参数

        Returns:
            (name, arguments) 元组，None 使用原始值
        """
        return None

    def after_tool_call(
        self,
        ctx: HookContext,
        name: str,
        arguments: dict,
        result: str
    ) -> str | None:
        """工具执行后。

        Args:
            ctx: 钩子上下文
            name: 工具名称
            arguments: 工具参数
            result: 工具结果

        Returns:
            修改后的结果，None 使用原始结果
        """
        return None

    def on_llm_error(
        self,
        ctx: HookContext,
        error: Exception
    ) -> str | None:
        """LLM 调用错误。

        Args:
            ctx: 钩子上下文
            error: 发生的异常

        Returns:
            回退内容，None = 不处理（交给后续 hook——全部 None 时 loop
                降级为 error 事件——异常不被重抛）
        """
        return None

    def on_tool_error(
        self,
        ctx: HookContext,
        name: str,
        arguments: dict,
        error: Exception
    ) -> str | None:
        """after_tool_call 钩子异常时的回退（2026-09-16 F2——文档对齐行为）。

        触发范围：仅 `after_tool_call` 钩子自身抛异常时被调用（逐个 hook
        取回退值）；**工具执行错误不经过本钩子**——内核把工具异常转为
        `is_error` 结果（"Error: ..."）返回给模型。

        Args:
            ctx: 钩子上下文
            name: 工具名称
            arguments: 工具参数
            error: 发生的异常

        Returns:
            回退结果（替代工具结果）；全部 hook 返回 None 时**保留原结果
            继续**（不重抛——钩子异常不污染主链；此前文档写"None 重新抛出"
            与 loop 实现不符——2026-09-16 以行为为准修正）
        """
        return None


class NoOpHook(AgentHook):
    """空钩子——所有方法返回 None。

    继承并覆盖所需方法。
    """
    pass
