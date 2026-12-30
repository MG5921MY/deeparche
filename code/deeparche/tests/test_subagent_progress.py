#!/usr/bin/env python3
"""T2 进度流 + 成本/耗时测试（2026-10-04；T2 修正 P1 后重写）。

修正要点（审阅方实测缺陷）：计数原挂 `done`（一条 run_stream 至多一次、
值为累计）⇒ 多轮 turns_used 恒 1、运行中 token 恒 0。现挂 **`usage` 事件**
（`core/loop.py:695`——每次 LLM 调用恰一次、值为该次增量）。

覆盖：
- 多轮（工具→工具→终答 = 3 次 LLM 调用）⇒ 终态 turns_used == 3
- 运行中（第 2 轮阻塞）⇒ turns_used ≥ 1、tokens.input > 0、cost 为 null
- 终态 ⇒ cost 为数字（既有 tracker 单源）
- 无进度对象 ⇒ progress_available=false + 数值 null（**不伪造全 0**）
- 回归锚点：终态 tokens == 各次 usage 增量之和
- structured=false ⇒ 现有文本格式不变（G5）
"""

import json
import re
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
from deeparche.orch.subagent_background import _SubAgentProgress  # noqa: E402
from deeparche.builtin.subagent_tool import register_subagent_tool  # noqa: E402

# 每轮 usage 增量（用于回归锚点：终态 == 各次之和）
_IN_PER_CALL = 7
_OUT_PER_CALL = 3


class MultiTurnLLM:
    """脚本化多轮：工具 → 工具 → 终答（3 次 LLM 调用）。

    gate_turn 轮阻塞（供"运行中"观测）；每轮 yield 一次 done（带该次 usage）。
    """

    def __init__(self, gate=None, gate_turn: int = 2, calls: int = 3):
        self._gate = gate
        self._gate_turn = gate_turn
        self._calls = calls
        self._turn = 0

    def stream(self, messages, tools=None, capabilities=None):
        self._turn += 1
        if self._gate is not None and self._turn == self._gate_turn:
            self._gate.wait(timeout=10)
        if self._turn < self._calls:
            yield SE(type="tool_call", tool_call={
                "id": f"tc{self._turn}", "name": "read",
                "arguments": {"path": f"f{self._turn}.py"}})
        else:
            yield SE(type="text", delta="终答")
        yield SE(type="done",
                 usage=Usage(input_tokens=_IN_PER_CALL, output_tokens=_OUT_PER_CALL))


def _make(llm_factory, type_max_turns=None):
    reg = ToolRegistry()
    reg.add(name="read", description="读文件",
            parameters={"type": "object",
                        "properties": {"path": {"type": "string"}},
                        "required": ["path"]},
            fn=lambda path: f"内容: {path}", read_only=True, risk_level="low",
            path_args=("path",))
    ctx = ContextManager(system_message="父系统（缓存红线锚点）")
    loop = AgentLoop(llm=None, context=ctx, tools=reg)
    _cfg_kw = {"max_turns": type_max_turns} if type_max_turns is not None else {}
    mgr = SubAgentManager(
        with_assembler(parent_loop=loop, parent_registry=reg,
                     background_runner=BackgroundRunner(),
                     llm_factory=llm_factory),
        SubAgentPolicy(configs={"all": SubAgentConfig(name="all",
                                                      description="全工具",
                                                      **_cfg_kw)},
                       max_concurrent=2, max_total=10, max_turns_max=0))
    register_subagent_tool(reg, mgr)
    return reg, mgr


def _bg_sid(reg, task="多轮任务"):
    out = reg.get("subagent").fn(task=task, subagent_type="all",
                                 background=True)
    m = re.search(r'<background_task subagent_id="([^"]+)"', out)
    assert m, out
    return m.group(1)


def _bg_task_id(reg, mgr, task="多轮任务"):
    sid = _bg_sid(reg, task)
    return sid, str(mgr.subagent_status(sid).get("task_id") or "")


# ---------------------------------------------------------------- 多轮计数

def test_multi_turn_terminal_counts():
    """多轮（3 次 LLM 调用，含 2 个工具轮）⇒ 终态 turns_used == 3。"""
    reg, mgr = _make(lambda: MultiTurnLLM(calls=3))
    sid, tid = _bg_task_id(reg, mgr)
    mgr.subagent_wait(sid, 10000)
    s = json.loads(mgr.status_background(tid, structured=True))
    assert s["progress_available"] is True, s
    assert s["status"] == "done", s
    assert s["turns_used"] == 3, f"应 3 次 LLM 调用（真实轮数）：{s}"
    assert s["tokens"]["input"] == _IN_PER_CALL * 3, s      # 回归锚点：各次之和
    assert s["tokens"]["output"] == _OUT_PER_CALL * 3, s
    assert isinstance(s["cost"], (int, float)), f"终态 cost 应为数字：{s}"
    # 名单状态同步（结构化单源）
    detail = mgr.subagent_status(sid)
    assert detail["display_status"] == "completed", detail
    assert detail["progress"]["turns_used"] == 3, detail
    print(f"✅ 多轮终态：turns_used={s['turns_used']}（真实 3）· "
          f"tokens={s['tokens']}（=各次增量之和）· cost={s['cost']}")


def test_running_progress_visible():
    """第 2 轮阻塞期间查 ⇒ turns_used ≥ 1、tokens.input > 0、cost = null。"""
    gate = threading.Event()
    reg, mgr = _make(lambda: MultiTurnLLM(gate=gate, gate_turn=2, calls=3))
    sid, tid = _bg_task_id(reg, mgr)
    # 等第 1 轮 usage 落地（轮询短等，避免 flaky）
    s = None
    for _ in range(100):
        s = json.loads(mgr.status_background(tid, structured=True))
        if s["turns_used"] >= 1:
            break
        threading.Event().wait(0.05)
    assert s["status"] == "running", f"应仍在运行（第 2 轮阻塞）：{s}"
    assert s["turns_used"] >= 1, f"运行中应已计 1 轮：{s}"
    assert s["tokens"]["input"] > 0, f"运行中 token 应 > 0：{s}"
    assert s["cost"] is None, f"运行中 cost 应为 null：{s}"
    # 名单状态也可观测进度
    detail = mgr.subagent_status(sid)
    assert detail["display_status"] == "background", detail
    assert detail["progress"]["turns_used"] >= 1, detail
    print(f"✅ 运行中可见：turns_used={s['turns_used']} · "
          f"tokens.input={s['tokens']['input']} · cost={s['cost']}（null）")
    gate.set()
    mgr.subagent_wait(sid, 10000)
    s2 = json.loads(mgr.status_background(tid, structured=True))
    assert s2["turns_used"] == 3, s2
    print(f"✅ 放行后终态：turns_used={s2['turns_used']} · cost={s2['cost']}")


def test_no_progress_object_not_faked():
    """无进度对象（普通后台任务）⇒ progress_available=false + 数值 null。"""
    reg, mgr = _make(lambda: MultiTurnLLM(calls=1))
    tid = mgr._deps.background_runner.submit(lambda: "x", {})
    s = json.loads(mgr.status_background(tid, structured=True))
    assert s["progress_available"] is False, s
    for k in ("turns_used", "max_turns", "current_action", "tool_calls_count",
              "tokens", "cost", "elapsed_ms"):
        assert s[k] is None, f"{k} 应为 null（不伪造全 0）：{s}"
    print("✅ 无进度对象：progress_available=false + 数值字段 null（不伪造全 0）")


def test_max_turns_is_effective_value():
    """max_turns 绑**生效值**（派生源 = 类型配置）——非工具参数原样。

    P2 修正：旧断言在"配置全 0"下与旧实现同值（**无红证可构造**）。现用
    类型配置 `max_turns=7`（工具参数未传）⇒ 生效值 7 ⇒ 快照必须为 7；
    若把绑定改回"工具参数原样"（None）⇒ 得 0 ⇒ **本断言失败**（可证伪）。
    """
    reg, mgr = _make(lambda: MultiTurnLLM(calls=2), type_max_turns=7)
    sid, tid = _bg_task_id(reg, mgr)
    mgr.subagent_wait(sid, 10000)
    s = json.loads(mgr.status_background(tid, structured=True))
    assert s["max_turns"] == 7, f"应绑生效值（类型配置 7 ⇒ 生效 7）：{s}"
    print(f"✅ max_turns 绑生效值：{s['max_turns']}（类型配置 7，工具参数未传）")


def test_text_path_unchanged():
    """structured=false ⇒ 现有文本格式（前缀 + 运行中/完成）不变（G5）。"""
    gate = threading.Event()
    reg, mgr = _make(lambda: MultiTurnLLM(gate=gate, gate_turn=1, calls=2))
    _sid, tid = _bg_task_id(reg, mgr)
    txt = mgr.status_background(tid)
    assert txt.startswith(f"任务 {tid}: "), txt
    assert "运行中" in txt, txt
    gate.set()
    mgr.wait_background(tid, timeout_ms=10000)
    txt2 = mgr.status_background(tid)
    assert txt2.startswith(f"任务 {tid}: 完成（结果 "), txt2
    print("✅ structured=false：文本格式不变（运行中/完成 前缀一致）")


def test_progress_unit_and_thread_safety():
    """`_SubAgentProgress` 单元：字段/成本单源/并发安全。"""
    p = _SubAgentProgress(subagent_id="s", max_turns=0)
    p.note_action("read()")
    p.note_turn(Usage(input_tokens=5, output_tokens=2))
    p.set_max_turns(20)
    assert p.snapshot()["cost"] is None, "运行中 cost 应 null"
    class _T:
        total_cost = 1.5
    p.attach_tracker(_T())
    p.mark("done")
    s = p.snapshot()
    assert s["cost"] == 1.5 and s["max_turns"] == 20 and s["turns_used"] == 1, s
    # 并发
    errs = []
    def _w():
        try:
            for _ in range(200):
                p.note_turn(Usage(input_tokens=1, output_tokens=1))
                p.snapshot()
        except Exception as e:  # noqa: BLE001
            errs.append(e)
    ts = [threading.Thread(target=_w) for _ in range(4)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert not errs, errs
    assert p.snapshot()["turns_used"] == 801, p.snapshot()
    print("✅ 单元：字段/成本单源（终态才出数字）/并发安全（4×200）")


if __name__ == "__main__":
    for fn in (test_multi_turn_terminal_counts, test_running_progress_visible,
               test_no_progress_object_not_faked, test_max_turns_is_effective_value,
               test_text_path_unchanged, test_progress_unit_and_thread_safety):
        fn()
    print("T2 进度流 + 成本/耗时测试全部通过 ✅")
