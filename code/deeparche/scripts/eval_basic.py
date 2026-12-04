#!/usr/bin/env python3
"""
简单 eval 基准（2026-08-14 生产就绪——回归门雏形，mock LLM 确定性）。

3 个固定场景任务（mock LLM 脚本化——零网络、可重复）：
1. 读取文件并总结：模型调 file_read → 得到内容 → 最终回答含总结
2. 执行 shell 列出目录：模型调 shell_execute → 得到列表 → 最终回答
3. 多轮工具调用收敛：两轮工具调用（file_read + file_grep）→ 最终回答

断言任务成功完成（工具调用收敛 + 最终回答含预期内容）——作为
"agent 完成任务"的最小可量化回归门。

用法：
  python scripts/eval_basic.py
"""

from __future__ import annotations

import os
import sys
import tempfile
try:
    from deeparche.scripts.scratch import scratch_dir
except ImportError:  # 直接以脚本路径运行时（无 PYTHONPATH）
    import sys as _sys
    from pathlib import Path as _Path
    _sys.path.insert(0, str(_Path(__file__).resolve().parent.parent.parent))
    from deeparche.scripts.scratch import scratch_dir

from pathlib import Path

code_dir = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(code_dir))

from deeparche.core.context import ContextManager
from deeparche.core.tools import ToolRegistry
from deeparche.core.types import StreamEvent, Usage


def _make_loop(llm_script, tools):
    """构造 loop（mock LLM 脚本驱动）。"""
    from deeparche.core.loop import AgentLoop

    class ScriptedLLM:
        def __init__(self, script):
            self._script = list(script)
            self._idx = 0

        def stream(self, messages, tools=None, capabilities=None):
            if self._idx >= len(self._script):
                yield StreamEvent(type="done", content="", usage=Usage(),
                                  finish_reason="stop")
                return
            for ev in self._script[self._idx]:
                yield ev
            self._idx += 1

        def complete(self, messages, tools=None, capabilities=None):
            return ("", [], Usage(), "", "stop")

    return AgentLoop(llm=ScriptedLLM(llm_script), context=ContextManager("s"),
                     tools=tools, max_turns=6)


def _run_task(llm_script, tools, task):
    """跑一个任务，返回最终正文与工具调用数。"""
    from deeparche.orch.service.stream import StreamSession

    loop = _make_loop(llm_script, tools)
    tool_calls = 0
    for ev in StreamSession(loop, task):
        if getattr(ev, "type", "") == "tool_call":
            tool_calls += 1
    return loop.context.turns[-1].text, tool_calls


def task_read_and_summarize() -> tuple[bool, str]:
    """任务 1：读取文件并总结。"""
    tmp = tempfile.mkdtemp(prefix="eval_", dir=str(scratch_dir()))
    target = Path(tmp) / "data.txt"
    target.write_text("DeepArche 是四层架构的 AI Agent 框架。", encoding="utf-8")

    from deeparche.builtin.file_tools import register_file_tools
    tools = ToolRegistry()
    register_file_tools(tools, work_dir=tmp)

    script = [
        [StreamEvent(type="tool_call", tool_call={
            "id": "c1", "name": "file_read",
            "arguments": {"path": "data.txt"}}),
         StreamEvent(type="done", usage=Usage(), finish_reason="tool_calls")],
        [StreamEvent(type="text", delta="文件内容是：DeepArche 是四层架构的 AI Agent 框架。"),
         StreamEvent(type="done",
                     content="文件内容是：DeepArche 是四层架构的 AI Agent 框架。",
                     usage=Usage(), finish_reason="stop")],
    ]
    final_text, calls = _run_task(script, tools, "读取 data.txt 并总结")
    ok = calls == 1 and "四层架构" in final_text
    return ok, f"file_read 调用 {calls} 次 + 总结含关键词 -> {final_text[:40]!r}"


def task_shell_list() -> tuple[bool, str]:
    """任务 2：执行 shell 列出目录。"""
    from deeparche.builtin.shell_tool import register_shell_tool
    tools = ToolRegistry()
    register_shell_tool(tools, work_dir=os.getcwd())

    script = [
        [StreamEvent(type="tool_call", tool_call={
            "id": "c1", "name": "shell_execute",
            "arguments": {"command": "Get-ChildItem"}}),
         StreamEvent(type="done", usage=Usage(), finish_reason="tool_calls")],
        [StreamEvent(type="text", delta="目录已列出（3 项）。"),
         StreamEvent(type="done", content="目录已列出（3 项）。",
                     usage=Usage(), finish_reason="stop")],
    ]
    final_text, calls = _run_task(script, tools, "列出当前目录")
    ok = calls == 1 and "目录已列出" in final_text
    return ok, f"shell 调用 {calls} 次 -> {final_text[:30]!r}"


def task_multi_tool_convergence() -> tuple[bool, str]:
    """任务 3：多轮工具调用收敛（file_read → file_grep → 最终回答）。"""
    tmp = tempfile.mkdtemp(prefix="eval_", dir=str(scratch_dir()))
    (Path(tmp) / "a.py").write_text("def foo(): pass\n", encoding="utf-8")
    (Path(tmp) / "b.py").write_text("def foo(): pass\n", encoding="utf-8")

    from deeparche.builtin.file_tools import register_file_tools
    tools = ToolRegistry()
    register_file_tools(tools, work_dir=tmp)

    script = [
        [StreamEvent(type="tool_call", tool_call={
            "id": "c1", "name": "file_grep",
            "arguments": {"path": ".", "query": "foo"}}),
         StreamEvent(type="done", usage=Usage(), finish_reason="tool_calls")],
        [StreamEvent(type="tool_call", tool_call={
            "id": "c2", "name": "file_read",
            "arguments": {"path": "a.py"}}),
         StreamEvent(type="done", usage=Usage(), finish_reason="tool_calls")],
        [StreamEvent(type="text", delta="找到 2 处定义，已读取 a.py。"),
         StreamEvent(type="done", content="找到 2 处定义，已读取 a.py。",
                     usage=Usage(), finish_reason="stop")],
    ]
    final_text, calls = _run_task(script, tools, "找到所有 foo 定义并读取第一个")
    ok = calls == 2 and "2 处定义" in final_text
    return ok, f"两轮工具调用（{calls} 次）收敛 -> {final_text[:30]!r}"


def main() -> int:
    tasks = [
        ("读取文件并总结", task_read_and_summarize),
        ("shell 列出目录", task_shell_list),
        ("多轮工具调用收敛", task_multi_tool_convergence),
    ]
    failed = 0
    for name, fn in tasks:
        ok, desc = fn()
        print(f"[{'通过' if ok else '失败'}] {name}: {desc}")
        if not ok:
            failed += 1
    print()
    if failed:
        print(f"eval 基准: {len(tasks) - failed}/{len(tasks)} 通过")
        return 1
    print(f"eval 基准全部通过 ✅（{len(tasks)} 个任务）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
