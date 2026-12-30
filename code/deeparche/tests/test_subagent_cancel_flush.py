#!/usr/bin/env python3
"""T4 取消残值回收 flush（+ F1 名单归一化）测试（2026-10-05）。

覆盖：
- 缺省（无 flush）⇒ 现有文本**逐字节不变**（G5 核心回归）
- flush=true（已产出内容）⇒ `<subagent_result status="cancelled">` +
  `[已取消——以下为部分产出]` + 残值非空
- flush=true（无残值）⇒ 明确"(无部分产出)"（不伪造）
- 未知 task_id ⇒ 可见错误
- F1：非法名单形状在**运行期路径**同样 fail-visible（不静默清空成全开放）
"""

import json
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
from deeparche.builtin.subagent_tool import register_subagent_tool  # noqa: E402

_TOOL = "subagent_cancel"


class PartialLLM:
    """默认：第 1 轮产出正文+工具调用；第 2 轮阻塞（可取消）。

    `block_turn=1` ⇒ 第 1 轮即阻塞（**尚无产出**——供"无残值"用例）。
    """

    def __init__(self, gate, block_turn: int = 2):
        self._gate = gate
        self._block_turn = block_turn
        self._t = 0

    def stream(self, messages, tools=None, capabilities=None):
        self._t += 1
        if self._t == self._block_turn:
            self._gate.wait(timeout=10)
        if self._t == 1 and self._block_turn != 1:
            yield SE(type="text", delta="部分产出内容")
            yield SE(type="tool_call", tool_call={
                "id": "tc1", "name": "read", "arguments": {"path": "a"}})
        elif self._t == 1:
            yield SE(type="text", delta="部分产出内容")
        else:
            yield SE(type="text", delta="后续内容")
        yield SE(type="done", usage=Usage(input_tokens=5, output_tokens=5))


def _make(gate, subagent_cfg=None, block_turn=2):
    reg = ToolRegistry()
    reg.add(name="read", description="读文件",
            parameters={"type": "object",
                        "properties": {"path": {"type": "string"}},
                        "required": ["path"]},
            fn=lambda path: f"内容: {path}", read_only=True, risk_level="low",
            path_args=("path",))
    loop = AgentLoop(llm=None, context=ContextManager("父"), tools=reg)
    mgr = SubAgentManager(
        with_assembler(parent_loop=loop, parent_registry=reg,
                     background_runner=BackgroundRunner(),
                     llm_factory=lambda: PartialLLM(gate, block_turn=block_turn),
                     toml_config={"subagent": subagent_cfg or {}}),
        SubAgentPolicy(configs={"all": SubAgentConfig(name="all", description="全")},
                       max_concurrent=2, max_total=10, max_turns_max=0))
    register_subagent_tool(reg, mgr)
    return reg, mgr


def _start(reg):
    import re
    out = reg.get("subagent").fn(task="长任务", subagent_type="all",
                                 background=True)
    return re.search(r'<background_task subagent_id="([^"]+)"', out).group(1)


def _wait_partial(mgr, sid, timeout=8.0):
    """等第 1 轮正文入库（context.turns 出现 assistant）。"""
    for _ in range(int(timeout / 0.05)):
        info = mgr._active.get(sid)
        ctx = info.get("context") if info else None
        if ctx is not None and any(getattr(t, "role", "") == "assistant"
                                   for t in getattr(ctx, "turns", ())):
            return True
        threading.Event().wait(0.05)
    return False


def test_no_flush_text_unchanged():
    """缺省（无 flush）⇒ 软取消文本（统一 subagent_id）。"""
    gate = threading.Event()
    reg, mgr = _make(gate)
    sid = _start(reg)
    _wait_partial(mgr, sid)
    out = reg.get(_TOOL).fn(subagent_id=sid)
    assert out == f"已取消后台子代理任务: {sid}（软取消——结果丢弃）", out
    print(f"✅ 无 flush ⇒ 软取消文本：{out}")
    gate.set()


def test_flush_returns_residual():
    """flush=true（已产出）⇒ status="cancelled" + 前缀 + 残值非空。"""
    gate = threading.Event()
    reg, mgr = _make(gate)
    sid = _start(reg)
    assert _wait_partial(mgr, sid), "第 1 轮正文未入库"
    out = reg.get(_TOOL).fn(subagent_id=sid, flush=True)
    assert out.startswith('<subagent_result status="cancelled" depth="0">'), out
    assert "[已取消——以下为部分产出]" in out, out
    assert "部分产出内容" in out, out
    assert "(无部分产出)" not in out, out
    print("✅ flush=true ⇒ 残值回收：")
    print("   ", out.replace("\n", " ⏎ ")[:150])
    gate.set()


def test_flush_no_residual():
    """flush=true 但**尚无产出**（第 1 轮即阻塞）⇒ 明确"(无部分产出)"（不伪造）。"""
    gate = threading.Event()          # 不 set：第 1 轮阻塞 ⇒ 无 assistant 正文
    reg, mgr = _make(gate, block_turn=1)
    sid = _start(reg)
    threading.Event().wait(0.4)       # 确保已进入阻塞（仍在运行）
    out = reg.get(_TOOL).fn(subagent_id=sid, flush=True)
    assert out.startswith('<subagent_result status="cancelled"'), out
    assert "(无部分产出)" in out, out
    print("✅ flush=true 无残值 ⇒ 明确标注 (无部分产出)（不伪造）")
    gate.set()


def test_unknown_task_visible_error():
    """未知 subagent_id ⇒ 可见错误（不抛）。"""
    gate = threading.Event()
    gate.set()
    reg, _mgr = _make(gate)
    out = reg.get(_TOOL).fn(subagent_id="bg-nope")
    assert "错误" in out and "不在当前名单" in out, out
    print("✅ 未知 subagent_id ⇒ 可见错误")


def test_f1_illegal_shape_fail_visible_at_runtime():
    """F1：非法名单形状在**运行期路径**也 fail-visible（不静默清空）。"""
    gate = threading.Event()
    gate.set()
    _reg, mgr = _make(gate, subagent_cfg={"model_allowlist": "mimo/*"})  # 非法
    try:
        mgr._model_lists()
    except ValueError as exc:
        assert "必须是字符串列表" in str(exc), exc
        print("✅ F1：运行期路径同样 fail-visible（ValueError，不静默全开放）")
        return
    raise AssertionError("非法形状不得静默放行")


def test_command_help_marks_task_id():
    """阶段1：旧 /subagent-cancel 删除；/subagent cancel 必填 <subagent_id>。"""
    from deeparche.product.orch.actions.base import cmd_help

    reg = ToolRegistry()
    register_subagent_tool(reg, manager=None)
    assert reg.find_command("/subagent-cancel") is None, "旧命令应已删除"
    spec = reg.find_command("/subagent")
    assert spec is not None, "命令未注册"
    assert "cancel <subagent_id> [--flush]" in spec.help, spec.help

    out: list[str] = []
    ctx = type("_HelpCtx", (), {"master_tools": reg, "tools": None})
    ctx.emit = lambda text, level="info": out.append(str(text))
    result = cmd_help(ctx, "/subagent")
    text = "\n".join(out)
    assert result.ok, result
    assert "subagent_id" in text and "cancel" in text, text
    print("✅ /subagent help + /help 详情含 subagent_id；旧 /subagent-cancel 删除")


if __name__ == "__main__":
    for fn in (test_no_flush_text_unchanged, test_flush_returns_residual,
               test_flush_no_residual, test_unknown_task_visible_error,
               test_f1_illegal_shape_fail_visible_at_runtime,
               test_command_help_marks_task_id):
        fn()
    print("T4 取消残值回收 + F1 + help 契约测试全部通过 ✅")
