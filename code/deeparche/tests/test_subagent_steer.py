#!/usr/bin/env python3
"""T5 subagent_steer 测试（2026-10-05）。

覆盖：
- 注入后子代理**下一轮输入**确实含该指令（从脚本化 LLM 收到的 messages 验证）
- 并发注入线程安全（无丢失）
- 对已结束任务 ⇒ **可见失败**（不静默）
- message 为空 ⇒ 可见拒绝
- 管理族单源含 subagent_steer（防"管理族不可授"漏项）
"""

import sys
import threading
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # 导入即钉扎临时根（.tmp/scratch/）
from deeparche.tests.support.subagent_fixture import with_assembler

from deeparche.core.background import BackgroundRunner  # noqa: E402
from deeparche.core.context import ContextManager  # noqa: E402
from deeparche.core.loop import AgentLoop  # noqa: E402
from deeparche.core.tools import ToolRegistry  # noqa: E402
from deeparche.core.types import StreamEvent as SE, Usage  # noqa: E402
from deeparche.orch.subagent import (  # noqa: E402
    SubAgentConfig, SubAgentDeps, SubAgentManager, SubAgentPolicy,
)
from deeparche.orch.tool_families import SUBAGENT_TOOL_NAMES  # noqa: E402
from deeparche.builtin.subagent_tool import register_subagent_tool  # noqa: E402


class RecordingLLM:
    """记录每轮收到的 messages；第 `block_turn` 轮阻塞（供运行中注入）。"""

    def __init__(self, gate, block_turn=2):
        self._gate = gate
        self._block_turn = block_turn
        self._t = 0
        self.seen: list[str] = []          # 每轮 messages 的拼接文本

    def stream(self, messages, tools=None, capabilities=None):
        self._t += 1
        self.seen.append("\n".join(
            str(m.get("content", "")) for m in (messages or [])))
        if self._t == self._block_turn:
            self._gate.wait(timeout=10)
        if self._t <= 2:
            # 前两轮都调工具 ⇒ 循环继续到第 3 轮（注入消费点）
            yield SE(type="text", delta=f"第{self._t}轮")
            yield SE(type="tool_call", tool_call={
                "id": f"c{self._t}", "name": "read",
                "arguments": {"path": "a"}})
        else:
            yield SE(type="text", delta=f"第{self._t}轮")
        yield SE(type="done", usage=Usage(input_tokens=1, output_tokens=1))


def _make(llm):
    reg = ToolRegistry()
    reg.add(name="read", description="读",
            parameters={"type": "object",
                        "properties": {"path": {"type": "string"}},
                        "required": ["path"]},
            fn=lambda path: f"内容: {path}", read_only=True, risk_level="low",
            path_args=("path",))
    loop = AgentLoop(llm=None, context=ContextManager("父"), tools=reg)
    mgr = SubAgentManager(
        with_assembler(parent_loop=loop, parent_registry=reg,
                     background_runner=BackgroundRunner(),
                     llm_factory=lambda: llm),
        SubAgentPolicy(configs={"all": SubAgentConfig(name="all", description="全")},
                       max_concurrent=2, max_total=10, max_turns_max=0))
    register_subagent_tool(reg, mgr)
    return reg, mgr


def _start(reg):
    import re
    out = reg.get("subagent").fn(task="长任务", subagent_type="all",
                                 background=True)
    return re.search(r'<background_task subagent_id="([^"]+)"', out).group(1)


def test_steer_reaches_next_turn():
    """注入后**下一轮输入**含该指令。"""
    gate = threading.Event()
    llm = RecordingLLM(gate, block_turn=2)
    reg, mgr = _make(llm)
    sid = _start(reg)
    for _ in range(100):                     # 等进入第 2 轮（阻塞中）
        if len(llm.seen) >= 2:
            break
        threading.Event().wait(0.05)
    assert len(llm.seen) >= 2, f"应已到第 2 轮：{len(llm.seen)}"
    assert "改看 X" not in llm.seen[-1], "注入前不应出现"
    r = reg.get("subagent_steer").fn(subagent_id=sid, message="别查了，改看 X")
    assert "已投递" in r, r
    gate.set()                               # 放行 → 第 3 轮输入应含指令
    mgr.subagent_wait(sid, 10000)
    assert any("改看 X" in s for s in llm.seen[2:]), \
        f"注入应进入后续轮输入：{llm.seen[2:]}"
    print("✅ 注入后下一轮输入含该指令")


def test_steer_concurrent_thread_safe():
    """并发注入 N 条 ⇒ 全部到达后续轮（无丢失）。"""
    gate = threading.Event()
    llm = RecordingLLM(gate, block_turn=2)
    reg, mgr = _make(llm)
    sid = _start(reg)
    for _ in range(100):
        if len(llm.seen) >= 2:
            break
        threading.Event().wait(0.05)
    msgs = [f"STEER-{i}-MARKER" for i in range(8)]
    ts = [threading.Thread(target=lambda m=m: reg.get("subagent_steer").fn(
        subagent_id=sid, message=m)) for m in msgs]
    [t.start() for t in ts]
    [t.join() for t in ts]
    gate.set()
    mgr.subagent_wait(sid, 10000)
    joined = "\n".join(llm.seen[2:])
    missing = [m for m in msgs if m not in joined]
    assert not missing, f"并发注入丢失：{missing}"
    print("✅ 并发注入线程安全（8 条全部到达——无丢失）")


def test_steer_ended_task_visible_failure():
    """已结束/终态 ⇒ 可见失败并提示用 subagent 续接。"""
    gate = threading.Event()
    gate.set()
    llm = RecordingLLM(gate, block_turn=99)   # 不阻塞 → 很快结束
    reg, mgr = _make(llm)
    sid = _start(reg)
    mgr.subagent_wait(sid, 10000)
    r = reg.get("subagent_steer").fn(subagent_id=sid, message="改看 X")
    assert r.startswith("错误:") and "不可转向" in r and "续接" in r, r
    assert f"subagent_id={sid}" in r, r
    print(f"✅ 已结束/终态 ⇒ 可见失败 + 续接提示：{r}")


def test_steer_empty_message_rejected():
    """message 为空 ⇒ 可见拒绝。"""
    gate = threading.Event()
    gate.set()
    llm = RecordingLLM(gate, block_turn=99)
    reg, _mgr = _make(llm)
    sid = _start(reg)
    r = reg.get("subagent_steer").fn(subagent_id=sid, message="   ")
    assert r.startswith("错误:") and "message" in r, r
    print(f"✅ 空 message ⇒ 可见拒绝：{r}")


def test_steer_unknown_task():
    """未知 subagent_id ⇒ 可见失败。"""
    gate = threading.Event()
    gate.set()
    llm = RecordingLLM(gate, block_turn=99)
    reg, _mgr = _make(llm)
    r = reg.get("subagent_steer").fn(subagent_id="bg-nope", message="x")
    assert r.startswith("错误:") and "不在当前名单" in r, r
    print(f"✅ 未知 subagent_id ⇒ 可见失败：{r}")


def test_steer_description_contract():
    """描述契约：仅运行中后台/下一次模型轮次/adopted·终态 ⇒ 提示续接。"""
    gate = threading.Event()
    gate.set()
    reg, _mgr = _make(RecordingLLM(gate, block_turn=99))
    desc = reg.get("subagent_steer").description
    assert "仍在运行的后台子代理" in desc, desc
    assert "下一次模型轮次" in desc, desc
    assert "adopted" in desc and "续接" in desc, desc
    assert "subagent_id" in desc, desc
    print("✅ steer 描述：运行中后台 / 下一次轮次 / adopted·终态提示续接")


def test_family_contains_steer():
    """管理族单源含 subagent_steer（防"管理族不可授"漏项）。"""
    assert "subagent_steer" in SUBAGENT_TOOL_NAMES, SUBAGENT_TOOL_NAMES
    print("✅ SUBAGENT_TOOL_NAMES 含 subagent_steer（单源完整）")


if __name__ == "__main__":
    for fn in (test_steer_reaches_next_turn, test_steer_concurrent_thread_safe,
               test_steer_ended_task_visible_failure,
               test_steer_empty_message_rejected, test_steer_unknown_task,
               test_steer_description_contract,
               test_family_contains_steer):
        fn()
    print("T5 subagent_steer 测试全部通过 ✅")
