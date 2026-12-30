#!/usr/bin/env python3
"""T5 修正 R3/R4 守卫（2026-10-06——判据自建，不复用审阅方探针）。

覆盖：
- R3：残值**不写进取消原因**（`t.error` 恒"已由用户取消"）⇒ 同一产出不得在
  「取消工具返回」**与**「wait/claim 呈现」两处各出现一次（语义混装 + 重复呈现）；
- R3：残值**读一次即删**（`cancel_residual()` 读时 `pop` ⇒ 第二次 None）；
- R3：`close(sid)` **不**清**未读**残值（清未读 = 把 close↔读取的窄竞态变成丢数据）；
- R3（缺省面 G5）：`flush` 缺省路径文本与取消原因**逐字节不变**，且不产残值；
- R4：`subagent_steer` 回执**不承诺**"下一轮生效"（两类窄窗下不成立）。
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
from deeparche.builtin.subagent_tool import register_subagent_tool  # noqa: E402

_CANCEL_TOOL = "subagent_cancel"
_STEER_TOOL = "subagent_steer"
_PARTIAL = "R3-PARTIAL-MARKER"
_PREFIX = "[已取消——以下为部分产出]"
_CANCEL_REASON = "已由用户取消"
_NO_FLUSH_TEXT = "已取消后台子代理任务: {tid}（软取消——结果丢弃）"


class PartialLLM:
    """第 1 轮：正文 + 工具调用；第 2 轮：阻塞（可取消/可转向）。"""

    def __init__(self, gate):
        self._gate = gate
        self._t = 0
        self.seen: list[str] = []

    def stream(self, messages, tools=None, capabilities=None):
        self._t += 1
        self.seen.append("\n".join(
            str(m.get("content", "")) for m in (messages or [])))
        if self._t == 2:
            self._gate.wait(timeout=10)
        if self._t == 1:
            yield SE(type="text", delta=_PARTIAL)
            yield SE(type="tool_call", tool_call={
                "id": "tc1", "name": "read",
                "arguments": {"path": "a"}})
        else:
            yield SE(type="text", delta="后续内容")
        yield SE(type="done", usage=Usage(input_tokens=1, output_tokens=1))


def _make(gate):
    reg = ToolRegistry()
    reg.add(name="read", description="读文件",
            parameters={"type": "object",
                        "properties": {"path": {"type": "string"}},
                        "required": ["path"]},
            fn=lambda path: f"内容: {path}", read_only=True, risk_level="low",
            path_args=("path",))
    loop = AgentLoop(llm=None, context=ContextManager("父"), tools=reg)
    llm = PartialLLM(gate)
    mgr = SubAgentManager(
        with_assembler(parent_loop=loop, parent_registry=reg,
                     background_runner=BackgroundRunner(),
                     llm_factory=lambda: llm),
        SubAgentPolicy(configs={"all": SubAgentConfig(name="all", description="全")},
                       max_concurrent=2, max_total=10, max_turns_max=0))
    register_subagent_tool(reg, mgr)
    return reg, mgr, llm


def _start(reg):
    import re
    out = reg.get("subagent").fn(task="长任务", subagent_type="all",
                                 background=True)
    return re.search(r'<background_task subagent_id="([^"]+)"', out).group(1)


def _tid(mgr, sid):
    return str(mgr.subagent_status(sid).get("task_id") or "")


def _wait_partial(mgr, sid, timeout=8.0):
    """等第 1 轮正文入库（`context.turns` 出现 assistant）——此刻必有残值。"""
    for _ in range(int(timeout / 0.05)):
        info = mgr._active.get(sid)
        ctx = info.get("context") if info else None
        if ctx is not None and any(getattr(t, "role", "") == "assistant"
                                   for t in getattr(ctx, "turns", ())):
            return True
        threading.Event().wait(0.05)
    return False


def test_r3_reason_carries_no_residual():
    """R3：残值不经取消原因交付（同一产出不重复呈现）。"""
    gate = threading.Event()
    reg, mgr, _llm = _make(gate)
    sid = _start(reg)
    tid = _tid(mgr, sid)
    assert _wait_partial(mgr, sid), "第 1 轮正文未入库"
    from deeparche.core.errors import ToolError
    try:
        out = reg.get(_CANCEL_TOOL).fn(subagent_id=sid, flush=True)
    except ToolError as _e:      # D06：信封失败面已迁哨兵（文案不变）
        out = str(_e)
    assert _PREFIX in out and _PARTIAL in out, out          # T4 语义不变：工具返回含残值
    task = mgr._deps.background_runner.get(tid)
    assert task is not None and task.status == "error", task
    assert task.error == _CANCEL_REASON, \
        f"取消原因不得混入残值：{task.error!r}"
    joined = mgr.subagent_wait(sid, 2000)
    assert _PARTIAL not in joined and _PREFIX not in joined, \
        f"同一产出不得二次呈现（wait 路径）：{joined!r}"
    gate.set()
    print(f"✅ R3：取消原因 = {task.error!r}；wait 呈现 = {joined!r}")


def test_r3_residual_read_once_then_gone():
    """R3：残值读一次即删（不累积、不二次交付）。"""
    gate = threading.Event()
    reg, mgr, _llm = _make(gate)
    sid = _start(reg)
    tid = _tid(mgr, sid)
    assert _wait_partial(mgr, sid), "第 1 轮正文未入库"
    assert mgr.cancel_background(tid, flush=True) is True
    first = mgr.cancel_residual(tid)
    assert first and _PARTIAL in first, f"首次应取到残值：{first!r}"
    assert mgr.cancel_residual(tid) is None, "读一次即删（第二次必须 None）"
    gate.set()
    print("✅ R3：残值读一次即删（第一次有 / 第二次 None）")


def test_r3_close_keeps_unread_residual():
    """R3：`close(sid)` 不清未读残值（close↔读取窄竞态不丢数据）。"""
    gate = threading.Event()
    reg, mgr, _llm = _make(gate)
    sid = _start(reg)
    tid = _tid(mgr, sid)
    assert _wait_partial(mgr, sid), "第 1 轮正文未入库"
    assert sid in mgr._active, "活动条目应在活跃表"
    assert mgr.cancel_background(tid, flush=True) is True
    mgr.close(sid)
    assert sid not in mgr._active, "close 应摘除活跃表"
    _res = mgr.cancel_residual(tid)
    assert _res and _PARTIAL in _res, \
        f"close 不得清未读残值（清 = 丢数据）：{_res!r}"
    gate.set()
    print("✅ R3：close(sid) 后未读残值仍可取（窄竞态不丢数据）")


def test_r3_default_path_bytes_unchanged():
    """G5：`flush` 缺省路径文本 + 取消原因逐字节不变，且不产残值。"""
    gate = threading.Event()
    reg, mgr, _llm = _make(gate)
    sid = _start(reg)
    tid = _tid(mgr, sid)
    assert _wait_partial(mgr, sid), "第 1 轮正文未入库"
    out = reg.get(_CANCEL_TOOL).fn(subagent_id=sid)
    assert out == _NO_FLUSH_TEXT.format(tid=sid), out
    task = mgr._deps.background_runner.get(tid)
    assert task is not None and task.error == _CANCEL_REASON, \
        f"缺省路径取消原因必须逐字节不变：{getattr(task, 'error', None)!r}"
    assert mgr.cancel_residual(tid) is None, "缺省路径不产残值"
    gate.set()
    print(f"✅ G5：缺省取消原因不变 {task.error!r} / 残值 None")


def test_r4_steer_receipt_non_committal():
    """R4：转向回执带条件（若仍在运行），不无条件承诺下一轮生效。"""
    gate = threading.Event()
    reg, _mgr, llm = _make(gate)
    sid = _start(reg)
    for _ in range(100):                       # 等进入第 2 轮（阻塞中 ⇒ 运行中）
        if len(llm.seen) >= 2:
            break
        threading.Event().wait(0.05)
    assert len(llm.seen) >= 2, f"应已到第 2 轮：{len(llm.seen)}"
    r = reg.get(_STEER_TOOL).fn(subagent_id=sid, message="改看 X")
    assert r == (f"已投递转向指令: {sid}"
                 f"（若子代理仍在运行，将在下一模型轮次生效）"), r
    assert "已投递转向指令（子代理下一轮生效）" not in r, r
    gate.set()
    print(f"✅ R4：回执带条件 {r!r}")


if __name__ == "__main__":
    for fn in (test_r3_reason_carries_no_residual,
               test_r3_residual_read_once_then_gone,
               test_r3_close_keeps_unread_residual,
               test_r3_default_path_bytes_unchanged,
               test_r4_steer_receipt_non_committal):
        fn()
    print("T5 修正 R3/R4 守卫全部通过 ✅")
