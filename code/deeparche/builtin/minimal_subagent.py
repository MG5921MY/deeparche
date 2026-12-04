"""极简子代理执行器（通道一——只依赖内核，前台同步执行）。

定位（子代理报告二——执行器协议）：
- 语义前提（不得曲解）：**子代理 = 另一个完整的主代理实例**——与主代理同一套装配
  与实现、**能力相同**；唯一区别是**驱动通道**（由另一个主代理经工具启动并操控）。
  下面这句是**父侧视角**（协议形态），**不是**"子代理是简化实现"；
- 子代理对父代理 = 一个普通工具：**任务进、结果出**；
- 本执行器是最小供给通道：只依赖 core（AgentLoop / ContextManager /
  ToolRegistry），不需要编排层（orch）——给"只用内核"的开发者，也是
  理解子代理原理的最小活教材；
- 控制模型：嵌套能力恒存在（递归注册同构执行器；S2 删除 allow_nested
  ——能力不再由父授予）+ `max_total` 配额（每个节点一份）。

用法（两种都支持）：
    from deeparche.builtin.minimal_subagent import (
        MinimalSubAgentExecutor, register_minimal_subagent)

    ex = MinimalSubAgentExecutor(llm=my_llm, tools=my_tools, max_total=0)
    register_minimal_subagent(my_tools, ex)   # 模型通道：注册名为 subagent 的工具
    print(ex.run("写一个排序函数"))            # 程序通道：任务进、结果出

安全边界（协议固定表述）：自有执行器的子代理，内部工具调用经宿主内核的
审批强制点（宿主 loop 的 safety_checker 经本执行器注入子循环继承）；
第三方执行器是黑盒——宿主只能审批"调用这个子代理"这一工具边界。

注册纪律（B1 2026-09-16）：本通道与托管通道（`register_subagent_tool`）
**同用工具名 `subagent`**——同一注册表**择一注册，勿同注册**（重复注册
会覆盖旧定义并打印告警；产品默认注册面为托管通道，本通道是平台可选通道
——教学/纯内核场景）。
"""

from __future__ import annotations

import threading
from typing import Any

from deeparche.core.subagent_result import format_subagent_result
from deeparche.core.context import ContextManager
from deeparche.core.loop import AgentLoop
from deeparche.core.tools import ToolRegistry

__all__ = ["MinimalSubAgentExecutor", "register_minimal_subagent"]

DEFAULT_SYSTEM_PROMPT = (
    "你是子代理：独立完成交给你的任务——你看不到父代理的上下文，"
    "任务描述是自包含的；完成后给出简洁结论，不要请求用户交互。"
)


class MinimalSubAgentExecutor:
    """最小子代理执行器（前台同步；嵌套 = 递归注册同构执行器）。

    Args:
        llm: LLMClient（宿主注入——执行器不创建模型连接）
        tools: 父工具注册表（克隆为子工具集——原注册表零触碰）
        system_prompt: 子代理系统提示词
        max_turns: 子循环最大轮次（默认 0 = 不限制——与内核 `0=不限` 语义统一）
        max_total: 本节点总调用配额（0 = 不限制——默认；>0 才限制）
        depth: 当前深度（展示用——嵌套执行器自动 +1）
        safety_checker: 宿主审批决策函数（可选；注入子循环——继承审批）
        hooks: 子循环 hooks（可选）
    """

    def __init__(self, *, llm: Any, tools: ToolRegistry,
                 system_prompt: str = DEFAULT_SYSTEM_PROMPT,
                 max_turns: int = 0,
                 max_total: int = 0, depth: int = 0,
                 safety_checker: Any = None, hooks: list | None = None) -> None:
        self.llm = llm
        self.tools = tools
        self.system_prompt = system_prompt
        self.max_turns = max_turns
        self.max_total = max_total
        self.depth = depth
        self.safety_checker = safety_checker
        self.hooks = list(hooks or [])
        self._calls = 0
        self._lock = threading.Lock()

    @property
    def calls(self) -> int:
        """本节点已执行次数（max_total>0 时余量 = max_total - calls）。"""
        return self._calls

    def run(self, task: str) -> str:
        """执行一次子代理调用——返回 <subagent_result> 结构化文本。"""
        text = str(task or "").strip()
        if not text:
            return format_subagent_result("error", self.depth, "错误: task 为空")
        with self._lock:
            if self.max_total and self._calls >= self.max_total:
                return format_subagent_result(
                    "error", self.depth,
                    f"子代理调用配额已用尽（max_total={self.max_total}）")
            self._calls += 1

        # 子循环：独立上下文 + 克隆工具视图（父注册表零触碰）
        context = ContextManager(system_message=self.system_prompt)
        child_tools = self.tools.clone(exclude={"subagent"})
        loop = AgentLoop(llm=self.llm, context=context, tools=child_tools,
                         max_turns=self.max_turns,
                         safety_checker=self.safety_checker, hooks=self.hooks)
        # 嵌套 = 递归：同构执行器再注册进子工具集（配额每节点一份）。
        # S2：不再由父授予 allow_nested——能力恒存在（是否调用由模型决定）。
        child = MinimalSubAgentExecutor(
            llm=self.llm, tools=child_tools,
            system_prompt=self.system_prompt, max_turns=self.max_turns,
            max_total=self.max_total,
            depth=self.depth + 1, safety_checker=self.safety_checker,
            hooks=self.hooks)
        register_minimal_subagent(child_tools, child)

        content = ""
        try:
            for ev in loop.run_stream(text):
                if ev.type == "text" and getattr(ev, "delta", ""):
                    content += ev.delta
                elif ev.type == "done" and getattr(ev, "content", ""):
                    content = ev.content
        except Exception as exc:  # 执行器边界：异常 → 结构化错误（父循环不中断）
            return format_subagent_result(
                "error", self.depth, f"子代理执行异常: {exc}")
        return format_subagent_result("ok", self.depth, content or "(无输出)")


def register_minimal_subagent(registry: ToolRegistry,
                              executor: MinimalSubAgentExecutor) -> None:
    """注册 subagent 工具（模型通道——与托管通道同一接缝语义）。"""
    def _run(**kw: Any) -> str:
        return executor.run(str(kw.get("task", "") or ""))

    registry.add(
        name="subagent",
        description=("启动一个子代理执行子任务（极简执行器——前台同步）。"
                     "task 必须自包含：子代理看不到父上下文。"),
        parameters={"type": "object",
                    "properties": {"task": {"type": "string"}},
                    "required": ["task"]},
        fn=_run,
    )