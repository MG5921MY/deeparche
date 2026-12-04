#!/usr/bin/env python3
"""T7 depends_on 依赖编排测试（2026-10-06）。

覆盖（逐条对应任务书 §二 验收判据）：
1. 依赖**完成**后 B 才启动（事件序 + "B 首次 LLM 调用时依赖已是 done"）；
2. 依赖**失败** ⇒ B 不启动 + 可见说明；
3. 依赖**被取消** ⇒ 同上；
4. 等待**超时** ⇒ 可见失败（小超时构造——有界）；
5. **环依赖** ⇒ fail-visible 拒绝（自依赖 + 双任务互依）；
6. **缺省路径逐字节不变**（基线 = 改动前 HEAD 版 orch+builtin 实跑冻结）；
7. **无死锁**：依赖链必然推进（A→B→C 三任务链）；
附：同步调用传 depends_on ⇒ 可见拒绝；空白 depends_on = 无依赖；
    core 侧依赖边记录（submit(wait_for=…)）。

真实链路：真实 `ToolRegistry` / `AgentLoop` / `SubAgentManager` /
`BackgroundRunner` + 脚本化 LLM（`llm_factory` 注入——确定性、无网络）。
"""

import re
import sys
import threading
import time
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # 导入即钉扎临时根（.tmp/scratch/）
from deeparche.tests.support.subagent_fixture import with_assembler

from deeparche.builtin.subagent_tool import register_subagent_tool  # noqa: E402
from deeparche.core.background import BackgroundRunner  # noqa: E402
from deeparche.core.context import ContextManager  # noqa: E402
from deeparche.core.loop import AgentLoop  # noqa: E402
from deeparche.core.tools import ToolRegistry  # noqa: E402
from deeparche.core.types import StreamEvent as SE, Usage  # noqa: E402
from deeparche.orch.subagent import (  # noqa: E402
    SubAgentConfig, SubAgentDeps, SubAgentManager, SubAgentPolicy,
)

_TAGS = ("TASK-A", "TASK-B", "TASK-C")


class Events:
    """事件序记录（子代理各在自有线程——加锁）。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._n = 0
        self.items: list[tuple[int, float, str, str]] = []

    def add(self, tag: str, what: str) -> None:
        with self._lock:
            self._n += 1
            self.items.append((self._n, time.time(), tag, what))

    def has(self, tag: str, what: str) -> bool:
        with self._lock:
            return any(i[2] == tag and i[3] == what for i in self.items)

    def seq_of(self, tag: str, what: str):
        with self._lock:
            for i in self.items:
                if i[2] == tag and i[3] == what:
                    return i[0]
        return None

    def t_of(self, tag: str, what: str):
        with self._lock:
            for i in self.items:
                if i[2] == tag and i[3] == what:
                    return i[1]
        return None

    def dump(self) -> str:
        with self._lock:
            return " | ".join(f"#{s} {tag}:{what}" for s, _t, tag, what in self.items)


class ScriptedLLM:
    """脚本化 LLM：按任务文本标记（TASK-A/B/C）分流记录，可阻塞、可失败。"""

    def __init__(self, ev: Events, block: dict | None = None,
                 fail: dict | None = None):
        self._ev = ev
        self._block = dict(block or {})    # tag → threading.Event（命中即阻塞）
        self._fail = dict(fail or {})      # tag → 异常消息（命中即抛）
        self.dep_probe = None              # 可选：callable(tag) → 依赖状态串

    def stream(self, messages, tools=None, capabilities=None):
        text = "\n".join(str(m.get("content", "")) for m in (messages or []))
        tag = "?"
        for cand in _TAGS:
            if cand in text:
                tag = cand[-1]
                break
        self._ev.add(tag, "llm_call")
        if self.dep_probe is not None:
            _dep = self.dep_probe(tag)
            if _dep:
                self._ev.add(tag, f"dep_status={_dep}")
        _gate = self._block.get(tag)
        if _gate is not None:
            _gate.wait(timeout=20)
        if tag in self._fail:
            raise RuntimeError(self._fail[tag])
        yield SE(type="text", delta=f"{tag} 完成")
        yield SE(type="done", usage=Usage(input_tokens=1, output_tokens=1))


def _make(llm, *, wait_timeout_ms: int = 20000, parent_llm=None):
    """真实 registry/loop/manager/BackgroundRunner + 脚本化 LLM。

    `wait_timeout_ms` 默认 20s（**非生产缺省的 1 小时**）——用例若回归成
    死等，20s 即暴露而不是挂住套件；超时用例用更小的显式值构造。
    `parent_llm` 提供时父 `AgentLoop` 走脚本化适配器（真实 loop 驱动）。
    """
    reg = ToolRegistry()
    reg.add(name="file_read", description="读",
            parameters={"type": "object",
                        "properties": {"path": {"type": "string"}},
                        "required": ["path"]},
            fn=lambda path: f"内容: {path}", read_only=True, risk_level="low",
            path_args=("path",))
    runner = BackgroundRunner()
    loop = AgentLoop(llm=parent_llm, context=ContextManager("父"), tools=reg,
                     background_runner=runner)
    mgr = SubAgentManager(
        with_assembler(parent_loop=loop, parent_registry=reg,
                     background_runner=runner,
                     llm_factory=lambda: llm),
        SubAgentPolicy(configs={"all": SubAgentConfig(name="all", description="全")},
                       max_concurrent=2, max_total=10, max_turns_max=0,
                       wait_timeout_ms=wait_timeout_ms))
    register_subagent_tool(reg, mgr)
    return reg, mgr


def _start_bg(reg, task: str, **kw) -> str:
    """经**工具面**启动后台子代理，返回 task_id（断言占位文本形态）。"""
    from deeparche.core.errors import ToolError
    try:
        out = reg.get("subagent").fn(task=task, subagent_type="all", background=True, **kw)
    except ToolError as _e:      # D06：信封失败面已迁哨兵（文案不变）
        out = str(_e)
    m = re.search(r'<background_task id="([^"]+)"', out)
    assert m is not None, f"应返回后台占位文本，实际: {out}"
    return m.group(1)


def _poll(pred, timeout: float, msg: str) -> None:
    """轮询等待（不靠 sleep 撞运气；超时即失败）。"""
    t0 = time.time()
    while time.time() - t0 < timeout:
        if pred():
            return
        time.sleep(0.02)
    raise AssertionError(f"{msg}（{timeout:.0f}s 内未出现）")


def _assert_absent(ev: Events, tag: str, what: str, window: float) -> None:
    """有界负检查：`window` 秒内该事件**不得**出现。

    窗口按"违规方启动延迟"设：若依赖门失效，子代理线程会立刻走完
    装配并调 LLM（实测 <10ms）——1.5s 窗口足以确定性捕获，且不会误报。
    """
    t0 = time.time()
    while time.time() - t0 < window:
        if ev.has(tag, what):
            break
        time.sleep(0.02)
    assert not ev.has(tag, what), \
        f"{tag} 在依赖完成前就启动了（{what} 已出现——违反 depends_on 契约）"


# ---- 1. 依赖完成后才启动 ------------------------------------------------

def test_dependent_starts_only_after_dependency_completes():
    """判据 1/7：A 阻塞中 ⇒ B 不启动；放行 A ⇒ B 自动启动，且启动时 A 已 done。"""
    a_gate = threading.Event()
    ev = Events()
    llm = ScriptedLLM(ev, block={"A": a_gate})
    reg, mgr = _make(llm)
    runner = mgr._deps.background_runner

    a_tid = _start_bg(reg, "TASK-A")
    b_tid = _start_bg(reg, "TASK-B", depends_on=a_tid)
    llm.dep_probe = lambda tag: (runner.get(a_tid).status if tag == "B" else None)

    _poll(lambda: ev.has("A", "llm_call"), 20, "A 未启动（前置条件失败）")
    _assert_absent(ev, "B", "llm_call", 1.5)          # 依赖未完成 ⇒ B 不启动

    a_gate.set()                                       # 放行依赖
    _poll(lambda: ev.has("B", "llm_call"), 20, "依赖完成后 B 未自动启动（疑似死锁）")
    out_b = mgr.wait_background(b_tid, timeout_ms=20000)
    out_a = mgr.wait_background(a_tid, timeout_ms=20000)

    assert ev.has("B", "dep_status=done"), \
        f"B 首次 LLM 调用时依赖应为 done：{ev.dump()}"
    assert ev.seq_of("A", "llm_call") < ev.seq_of("B", "llm_call"), ev.dump()
    assert ev.t_of("A", "llm_call") < ev.t_of("B", "llm_call"), ev.dump()
    assert 'status="ok"' in out_a and 'status="ok"' in out_b, (out_a, out_b)
    print(f"✅ 依赖完成前 B 未启动；B 启动时依赖 state=done")
    print(f"   事件序: {ev.dump()}")
    print(f"   B 结果: {out_b.splitlines()[0]}")


# ---- 2/3. 依赖失败 / 被取消 ⇒ 不启动 + 可见说明 --------------------------

def test_failed_dependency_blocks_dependent():
    """判据 2：A 失败 ⇒ B 不启动，B 结果信封 status=error 且点明依赖与状态。"""
    ev = Events()
    llm = ScriptedLLM(ev, fail={"A": "A 内部炸了"})
    reg, mgr = _make(llm)

    a_tid = _start_bg(reg, "TASK-A")
    b_tid = _start_bg(reg, "TASK-B", depends_on=a_tid)
    out_a = mgr.wait_background(a_tid, timeout_ms=20000)
    out_b = mgr.wait_background(b_tid, timeout_ms=20000)

    assert '<subagent_result status="error"' in out_b, out_b
    assert "未成功完成" in out_b and a_tid in out_b, out_b
    assert not ev.has("B", "llm_call"), f"依赖失败时 B 不得启动：{ev.dump()}"
    print(f"✅ A 失败 ⇒ B 不启动（B 未调 LLM）")
    print(f"   A 结果: {out_a.splitlines()[0]}")
    print(f"   B 结果: {out_b}")


def test_cancelled_dependency_blocks_dependent():
    """判据 3：A 被 subagent_cancel 取消 ⇒ B 不启动 + 可见说明（取消=非成功）。"""
    a_gate = threading.Event()
    ev = Events()
    llm = ScriptedLLM(ev, block={"A": a_gate})
    reg, mgr = _make(llm)

    a_tid = _start_bg(reg, "TASK-A")
    _poll(lambda: ev.has("A", "llm_call"), 20, "A 未启动（前置条件失败）")
    b_tid = _start_bg(reg, "TASK-B", depends_on=a_tid)
    assert mgr.cancel_background(a_tid) is True, "取消运行中的 A 应成功"
    out_b = mgr.wait_background(b_tid, timeout_ms=20000)

    assert '<subagent_result status="error"' in out_b, out_b
    assert a_tid in out_b and "未成功完成" in out_b, out_b
    assert "已由用户取消" in out_b, f"说明应点明依赖的状态原因：{out_b}"
    assert not ev.has("B", "llm_call"), f"依赖被取消时 B 不得启动：{ev.dump()}"
    a_gate.set()                                       # 收尾：放行 A 线程退出
    print("✅ A 被取消 ⇒ B 不启动 + 可见说明")
    print(f"   B 结果: {out_b}")


# ---- 4. 超时 ⇒ 可见失败 -------------------------------------------------

def test_dependency_wait_timeout_visible_failure():
    """判据 4：等待**有界**；超时 ⇒ B 未启动 + 文本含"依赖等待超时"/"超时上限"。"""
    a_gate = threading.Event()
    ev = Events()
    llm = ScriptedLLM(ev, block={"A": a_gate})
    reg, mgr = _make(llm, wait_timeout_ms=300)         # 策略小值（0.3s）
    a_tid = _start_bg(reg, "TASK-A")
    _poll(lambda: ev.has("A", "llm_call"), 20, "A 未启动（前置条件失败）")
    b_tid = _start_bg(reg, "TASK-B", depends_on=a_tid)

    t0 = time.time()
    out_b = mgr.wait_background(b_tid, timeout_ms=20000)
    dt = time.time() - t0

    assert '<subagent_result status="error"' in out_b, out_b
    assert "依赖等待超时" in out_b and "超时上限" in out_b, out_b
    assert a_tid in out_b and "wait_timeout_ms=300" in out_b, out_b
    assert not ev.has("B", "llm_call"), f"超时后 B 不得启动：{ev.dump()}"
    assert dt < 10, f"等待应被 0.3s 上限截断（实际 {dt:.2f}s）"
    a_gate.set()                                       # 收尾
    print(f"✅ 超时 ⇒ 可见失败（等待 {dt:.2f}s 被 0.3s 上限截断）；B 未启动")
    print(f"   B 结果: {out_b}")


# ---- 5. 环依赖 ⇒ 提交期 fail-visible 拒绝 -------------------------------

def test_self_dependency_rejected_at_submit():
    """判据 5a：自依赖（depends_on == 本任务 id）⇒ 拒绝，不建任务、不起线程。"""
    ev = Events()
    reg, mgr = _make(ScriptedLLM(ev))
    runner = mgr._deps.background_runner

    # 全新 runner ⇒ 首个后台任务 id 必为 bg-1 ⇒ depends_on="bg-1" = 自依赖
    from deeparche.core.errors import ToolError
    try:
        out = reg.get("subagent").fn(task="TASK-A", subagent_type="all",
                                     background=True, depends_on="bg-1")
    except ToolError as _e:      # D06：信封失败面已迁哨兵（文案不变）
        out = str(_e)

    assert '<subagent_result status="error"' in out, out
    assert "依赖环拒绝" in out and "bg-1 → bg-1" in out, out
    assert runner.get("bg-1") is None, "拒绝时不得创建任务"
    assert mgr.list_background_tasks() == [], "拒绝时不得有运行中任务"
    assert mgr._bg_progress == {}, "提交前登记的进度对象应被回收（无悬挂簿记）"
    assert not ev.has("A", "llm_call"), "拒绝后不得启动子代理"
    print("✅ 自依赖 ⇒ 提交期 fail-visible 拒绝（未建任务、未起线程、无悬挂簿记）")
    print(f"   工具返回: {out}")


def test_mutual_dependency_rejected_at_submit():
    """判据 5b：A→B 且 B→A ⇒ 第二次提交期拒绝（链路可见）；A 依赖不存在 ⇒ 即刻失败。"""
    ev = Events()
    reg, mgr = _make(ScriptedLLM(ev))
    runner = mgr._deps.background_runner

    # A 依赖"尚不存在"的 bg-2：提交期无从判定 ⇒ 接受（依赖可晚于本任务出现）
    from deeparche.core.errors import ToolError
    try:
        out_a = reg.get("subagent").fn(task="TASK-A", subagent_type="all",
                                       background=True, depends_on="bg-2")
    except ToolError as _e:      # D06：信封失败面已迁哨兵（文案不变）
        out_a = str(_e)
    a_tid = re.search(r'<background_task id="([^"]+)"', out_a).group(1)
    assert a_tid == "bg-1", a_tid

    # B 依赖 bg-1 ⇒ 待建边 bg-2→bg-1 与既有边 bg-1→bg-2 成环 ⇒ 提交期拒绝
    from deeparche.core.errors import ToolError
    try:
        out_b = reg.get("subagent").fn(task="TASK-B", subagent_type="all",
                                       background=True, depends_on=a_tid)
    except ToolError as _e:      # D06：信封失败面已迁哨兵（文案不变）
        out_b = str(_e)
    assert '<subagent_result status="error"' in out_b, out_b
    assert "依赖环拒绝" in out_b and "bg-2 → bg-1 → bg-2" in out_b, out_b
    assert runner.get("bg-2") is None, "环拒绝时不得创建任务"

    # A 的依赖 id 从未提交 ⇒ **即刻**可见失败（不空等整个超时窗口）
    t0 = time.time()
    out_a_done = mgr.wait_background(a_tid, timeout_ms=20000)
    dt = time.time() - t0
    assert '<subagent_result status="error"' in out_a_done, out_a_done
    assert "依赖任务不存在" in out_a_done and "bg-2" in out_a_done, out_a_done
    assert dt < 10, f"依赖不存在应即刻失败（实际 {dt:.2f}s）"
    assert not ev.has("A", "llm_call") and not ev.has("B", "llm_call")
    print(f"✅ 互依 ⇒ 提交期拒绝（{dt:.2f}s）；A 因依赖不存在即刻可见失败")
    print(f"   B 工具返回: {out_b}")
    print(f"   A 结果: {out_a_done}")


# ---- 6. 缺省路径逐字节不变 ---------------------------------------------

_GOLD_PLACEHOLDER = ('<background_task id="bg-1">子代理后台执行中——完成后将自动'
                     "注入结果，不要轮询或重复此任务</background_task>")
_GOLD_RESULT = ('<subagent_result status="ok" depth="1" label="L1">\n'
                "<summary>结果正文-ABC</summary>\n"
                "结果正文-ABC\n</subagent_result>")


class _FixedLLM:
    def stream(self, messages, tools=None, capabilities=None):
        yield SE(type="text", delta="结果正文-ABC")
        yield SE(type="done", usage=Usage(input_tokens=3, output_tokens=5))


def test_default_path_byte_identical_to_pre_change():
    """判据 6 / G5：不传 depends_on ⇒ 占位文本/结果/状态**逐字节等于改动前**。

    基线来源 = 改动前 HEAD 版 `orch/subagent_background.py` +
    `builtin/subagent_tool.py` 在**同一场景**下的实跑输出（见报告 G5 小节：
    OLD 与 NEW 三项逐字节相同）。此处把该基线**冻结为断言** ⇒ 任何对缺省
    路径字节的改动都会被本守卫拦下。
    """
    reg = ToolRegistry()
    reg.add(name="file_read", description="读",
            parameters={"type": "object",
                        "properties": {"path": {"type": "string"}},
                        "required": ["path"]},
            fn=lambda path: f"内容: {path}", read_only=True, risk_level="low",
            path_args=("path",))
    loop = AgentLoop(llm=None, context=ContextManager("父"), tools=reg)
    mgr = SubAgentManager(
        with_assembler(parent_loop=loop, parent_registry=reg,
                     background_runner=BackgroundRunner(),
                     llm_factory=lambda: _FixedLLM()),
        SubAgentPolicy(configs={"all": SubAgentConfig(name="all", description="全")},
                       max_concurrent=2, max_total=10, max_turns_max=0,
                       wait_timeout_ms=20000))
    register_subagent_tool(reg, mgr)

    from deeparche.core.errors import ToolError
    try:
        placeholder = reg.get("subagent").fn(
            task="TASK-默认路径", subagent_type="all", background=True, label="L1")
    except ToolError as _e:      # D06：信封失败面已迁哨兵（文案不变）
        placeholder = str(_e)
    tid = re.search(r'<background_task id="([^"]+)"', placeholder).group(1)
    result = mgr.wait_background(tid, timeout_ms=10000)
    task = mgr._deps.background_runner.get(tid)

    assert placeholder == _GOLD_PLACEHOLDER, f"缺省占位文本变化: {placeholder!r}"
    assert result == _GOLD_RESULT, f"缺省结果文本变化: {result!r}"
    assert task.status == "done", task.status
    assert task.wait_for is None, f"缺省不得建依赖边: {task.wait_for!r}"
    print("✅ 缺省路径逐字节等于改动前（占位/结果/状态；无依赖边）")
    print(f"   placeholder == {_GOLD_PLACEHOLDER!r}")
    print(f"   result      == {_GOLD_RESULT!r}")


def test_blank_depends_on_means_no_dependency():
    """空白 depends_on = 无依赖（等同缺省）——不建边、不进门。"""
    ev = Events()
    llm = ScriptedLLM(ev)
    reg, mgr = _make(llm)
    tid = _start_bg(reg, "TASK-A", depends_on="   ")
    out = mgr.wait_background(tid, timeout_ms=20000)
    assert 'status="ok"' in out, out
    assert mgr._deps.background_runner.get(tid).wait_for is None
    print("✅ 空白 depends_on = 无依赖（结果 ok、无依赖边）")


def test_core_edge_recorded_and_cycle_bounded():
    """core 侧：submit(wait_for=…) 记录依赖边；自依赖/互相成环即拒绝。"""
    from deeparche.core.background import DependencyCycleError
    runner = BackgroundRunner()
    t1 = runner.submit(lambda: "a")
    t2 = runner.submit(lambda: "b", wait_for=t1)
    assert runner.get(t1).wait_for is None and runner.get(t2).wait_for == t1
    # 自依赖（本任务 id = bg-3，wait_for 也指 bg-3）
    try:
        runner.submit(lambda: "c", wait_for="bg-3")
        raise AssertionError("自依赖应被拒绝")
    except DependencyCycleError as exc:
        assert "bg-3 → bg-3" in str(exc), exc
    # 互依：bg-4 → bg-5，随后 bg-5 → bg-4（第二次提交期拒绝）
    t4 = runner.submit(lambda: "d", wait_for="bg-5")
    assert t4 == "bg-4"
    try:
        runner.submit(lambda: "e", wait_for=t4)
        raise AssertionError("互依环应被拒绝")
    except DependencyCycleError as exc:
        assert "bg-5 → bg-4 → bg-5" in str(exc), exc
    assert runner.get("bg-5") is None, "环拒绝不得建任务"
    print("✅ core 依赖边记录 + 有界环检测（自依赖 / 互依均拒绝、不建任务）")


# ---- 7. 无死锁：依赖链必然推进 -----------------------------------------

def test_chain_advances_no_deadlock():
    """判据 7：A→B→C 三任务链（含传递依赖门）全部推进到 ok，顺序正确。"""
    ev = Events()
    llm = ScriptedLLM(ev)
    reg, mgr = _make(llm)
    runner = mgr._deps.background_runner

    # 全新 runner ⇒ id 可预测（bg-1/2/3）——**提交前**注册探针，避免与
    # "A 秒完 ⇒ B 立刻启动"竞态（探针读的是 B/C 首次调用 LLM 时依赖的状态）
    _ids = {"B": "bg-1", "C": "bg-2"}
    llm.dep_probe = lambda tag: (runner.get(_ids[tag]).status
                                 if tag in _ids else None)

    a_tid = _start_bg(reg, "TASK-A")
    b_tid = _start_bg(reg, "TASK-B", depends_on=a_tid)
    c_tid = _start_bg(reg, "TASK-C", depends_on=b_tid)
    assert (a_tid, b_tid, c_tid) == ("bg-1", "bg-2", "bg-3"), (a_tid, b_tid, c_tid)

    outs = {t: mgr.wait_background(t, timeout_ms=20000) for t in (a_tid, b_tid, c_tid)}
    for t, o in outs.items():
        assert 'status="ok"' in o, (t, o)
    assert ev.has("B", "dep_status=done") and ev.has("C", "dep_status=done"), ev.dump()
    assert (ev.seq_of("A", "llm_call") < ev.seq_of("B", "llm_call")
            < ev.seq_of("C", "llm_call")), ev.dump()
    print("✅ A→B→C 依赖链全部推进（无死锁）；事件序严格 A<B<C")
    print(f"   事件序: {ev.dump()}")


# ---- 真实 loop 驱动（脚本化父适配器）-----------------------------------

class ParentScriptedLLM:
    """父代理脚本化 LLM：轮 1 调 subagent(A)；轮 2 从**工具结果**取 bg id 后
    调 subagent(B, depends_on=该 id)（与真实模型用法一致——id 来自占位文本）；
    轮 3+ 出终答（无工具调用 ⇒ 触发 loop 的 wait_all 注入收口）。"""

    def __init__(self, ev: Events, sub_llm: ScriptedLLM, holder: dict):
        self._ev = ev
        self._sub_llm = sub_llm
        self._holder = holder
        self.turn = 0
        self.seen: list[str] = []          # 每轮 LLM 实收 messages 拼接文本

    def stream(self, messages, tools=None, capabilities=None):
        self.turn += 1
        self._ev.add("P", f"llm_call_{self.turn}")
        text = "\n".join(str(m.get("content", "")) for m in (messages or []))
        self.seen.append(text)
        if self.turn == 1:
            yield SE(type="tool_call", tool_call={
                "id": "c1", "name": "subagent",
                "arguments": {"task": "TASK-A", "subagent_type": "all",
                              "background": True}})
        elif self.turn == 2:
            m = re.search(r'<background_task id="(bg-\d+)"', text)
            assert m is not None, f"轮 2 输入应含轮 1 的后台占位文本: {text[-400:]}"
            a_tid = m.group(1)
            self._holder["a"] = a_tid
            # 探针**此刻**注册（B 的依赖门保证 B 尚未启动——确定性）
            runner = self._holder["runner"]
            self._sub_llm.dep_probe = lambda tag: (
                runner.get(a_tid).status if tag == "B" else None)
            yield SE(type="tool_call", tool_call={
                "id": "c2", "name": "subagent",
                "arguments": {"task": "TASK-B", "subagent_type": "all",
                              "background": True, "depends_on": a_tid}})
        else:
            yield SE(type="text", delta="父代理完成")
        yield SE(type="done", usage=Usage(input_tokens=1, output_tokens=1))


def test_real_loop_dependency_chain():
    """真实 loop 驱动的脚本化链路：父 loop 轮 1 起 A、轮 2 起 B(depends_on=A)，
    轮 3 无工具调用 ⇒ loop 的 wait_all 收口注入 ⇒ B 的结果为依赖门之后所得。"""
    ev = Events()
    sub_llm = ScriptedLLM(ev)
    holder: dict = {}
    parent = ParentScriptedLLM(ev, sub_llm, holder)
    reg, mgr = _make(sub_llm, parent_llm=parent)
    holder["runner"] = mgr._deps.background_runner

    tools_used: list[str] = []
    for evt in mgr._deps.parent_loop.run_stream("父任务：先 A 后 B"):
        if evt.type == "tool_result":
            tools_used.append(f"{getattr(evt, 'tool_name', '')}:{getattr(evt, 'tool_call_id', '')}")
        if evt.type == "error":
            raise AssertionError(f"父 loop 报错: {evt.delta}")

    a_tid = holder.get("a")
    assert a_tid is not None, "父 loop 未成功提交 A"
    assert parent.turn >= 4, f"父 loop 未按预期推进（turn={parent.turn}）"
    assert ev.has("B", "dep_status=done"), f"B 启动时依赖应为 done: {ev.dump()}"
    assert (ev.seq_of("A", "llm_call") < ev.seq_of("B", "llm_call")), ev.dump()
    assert len(tools_used) == 2 and all("subagent" in t for t in tools_used), tools_used

    # 工具结果（父代理实收）= 两个后台占位文本（id 来自真实分配）
    _tool_parts = [str(getattr(p, "tool_result", "") or "")
                   for t in mgr._deps.parent_loop.context.turns
                   for p in (getattr(t, "parts", ()) or [])
                   if getattr(p, "tool_result", None)]
    assert len(_tool_parts) == 2, _tool_parts
    assert f'id="{a_tid}"' in _tool_parts[0], _tool_parts[0]
    # 收口注入：loop 的 wait_all 把 A/B 完成结果注入父上下文（LLM 实收可见）
    _last = parent.seen[-1]
    assert _last.count('<subagent_result status="ok"') >= 2, _last[-800:]
    for _tid in (a_tid, "bg-2"):
        assert f"[后台任务 {_tid} 完成]" in _last, (_tid, _last[-800:])
    print("✅ 真实 loop 驱动链路：A/B 经真实工具分派提交；B 依赖门生效")
    print(f"   父 loop 轮数={parent.turn}；工具结果={tools_used}")
    print(f"   事件序: {ev.dump()}")
    # 注（2026-10-09）：计数表达式**先取出**再进 f-string——f-string 的替换字段
    # 不得含反斜杠（本仓 requires-python >=3.10，PEP 701 的放宽不可用）。
    _ok_envelopes = _last.count('<subagent_result status="ok"')
    print(f"   收口注入（父 LLM 第 {parent.turn} 轮实收）含 {_ok_envelopes} 个 ok 信封")


# ---- 附：同步 + depends_on ⇒ 可见拒绝 -----------------------------------

def test_sync_depends_on_rejected():
    """同步调用传 depends_on ⇒ **可见拒绝**（不静默忽略参数）。"""
    ev = Events()
    reg, mgr = _make(ScriptedLLM(ev))
    from deeparche.core.errors import ToolError
    try:
        out = reg.get("subagent").fn(task="TASK-A", subagent_type="all",
                                     depends_on="bg-1")     # 无 background ⇒ 同步
    except ToolError as _e:      # D06：信封失败面已迁哨兵（文案不变）
        out = str(_e)
    assert '<subagent_result status="error"' in out, out
    assert "depends_on 仅对**后台执行**有效" in out, out
    assert mgr.list_background_tasks() == [], "拒绝时不得提交后台任务"
    assert not ev.has("A", "llm_call"), "拒绝后不得启动子代理"
    print("✅ 同步 + depends_on ⇒ 可见拒绝（未提交后台任务、未启动子代理）")
    print(f"   工具返回: {out}")


if __name__ == "__main__":
    for fn in (test_dependent_starts_only_after_dependency_completes,
               test_failed_dependency_blocks_dependent,
               test_cancelled_dependency_blocks_dependent,
               test_dependency_wait_timeout_visible_failure,
               test_self_dependency_rejected_at_submit,
               test_mutual_dependency_rejected_at_submit,
               test_default_path_byte_identical_to_pre_change,
               test_blank_depends_on_means_no_dependency,
               test_core_edge_recorded_and_cycle_bounded,
               test_chain_advances_no_deadlock,
               test_real_loop_dependency_chain,
               test_sync_depends_on_rejected):
        fn()
    print("\nT7 depends_on 测试全部通过 ✅")
