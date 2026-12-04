#!/usr/bin/env python3
"""极简子代理执行器测试（通道一——执行器协议：任务进、结果出）。

覆盖：
- 结果结构化包裹（status/depth）
- max_total 配额（每节点一份）与空任务错误
- 嵌套能力恒存在（S2 删除 allow_nested）：子循环内 subagent 工具可用
  （递归注册同构执行器）
"""

import sys
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402

from deeparche.core.tools import ToolRegistry  # noqa: E402
from deeparche.core.types import StreamEvent  # noqa: E402
from deeparche.builtin.minimal_subagent import (  # noqa: E402
    MinimalSubAgentExecutor,
    register_minimal_subagent,
)


class ScriptedLLM:
    """脚本化 LLM：按调用序号产出事件列表（超出复用最后一段）。"""

    def __init__(self, scripts):
        self.scripts = scripts
        self.calls = 0

    def stream(self, messages, tools=None, capabilities=None):
        self.calls += 1
        script = self.scripts[min(self.calls - 1, len(self.scripts) - 1)]
        for item in script:
            yield item


def _tools() -> ToolRegistry:
    reg = ToolRegistry()
    reg.add(name="noop", description="d",
            parameters={"type": "object", "properties": {}},
            fn=lambda **kw: "ok")
    return reg


def test_run_task_in_result_out():
    """任务进、结果出：结构化包裹 + 调用计数。"""
    llm = ScriptedLLM([[StreamEvent(type="text", delta="子结论"),
                        StreamEvent(type="done", content="子结论")]])
    ex = MinimalSubAgentExecutor(llm=llm, tools=_tools())
    out = ex.run("分析任务")
    assert out.startswith('<subagent_result status="ok" depth="0">'), out
    assert "子结论" in out
    assert ex.calls == 1
    print("✅ 极简执行器：任务进、结果出（结构化包裹 + 计数）")


def test_quota_and_empty():
    """max_total 配额（每节点一份）+ 空任务错误。"""
    llm = ScriptedLLM([[StreamEvent(type="done", content="x")]])
    ex = MinimalSubAgentExecutor(llm=llm, tools=_tools(), max_total=1)
    assert "ok" in ex.run("a")
    out2 = ex.run("b")
    assert "配额已用尽" in out2 and ex.calls == 1, out2
    assert "task 为空" in ex.run("  ")
    print("✅ 极简执行器：max_total 配额（每节点一份）+ 空任务错误")


def test_nested_recursion():
    """S2：嵌套能力恒存在（无 allow_nested）——子循环内 subagent 工具可用
    （递归执行器），配额独立。"""
    llm = ScriptedLLM([
        # 1) 外层子代理：请求嵌套子代理
        [StreamEvent(type="tool_call", tool_call={
            "name": "subagent", "arguments": {"task": "内层任务"}, "id": "t1"}),
         StreamEvent(type="done", content="")],
        # 2) 内层子代理：直接回答
        [StreamEvent(type="text", delta="内层结论"),
         StreamEvent(type="done", content="内层结论")],
        # 3) 外层子代理：汇总
        [StreamEvent(type="text", delta="外层结论"),
         StreamEvent(type="done", content="外层结论")],
    ])
    reg = _tools()
    ex = MinimalSubAgentExecutor(llm=llm, tools=reg)
    register_minimal_subagent(reg, ex)  # 宿主侧注册（模型通道）
    out = ex.run("外层任务")
    assert "外层结论" in out, out
    assert llm.calls == 3, f"应有外层/内层/汇总三次 LLM 调用，实际 {llm.calls}"
    print("✅ 极简执行器：嵌套恒存在（嵌套工具可用 + 三层调用）")


if __name__ == "__main__":
    setup_stdout()
    for fn in (test_run_task_in_result_out, test_quota_and_empty,
               test_nested_recursion):
        fn()
    print("极简执行器测试全部通过 ✅")
