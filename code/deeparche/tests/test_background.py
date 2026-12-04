"""后台任务（异步执行）测试——BackgroundRunner + loop 异步链路。

覆盖：
1. BackgroundRunner 单元（提交/完成/等待/不重复注入/错误任务/截断）
2. loop 异步链路（后台工具占位 → done 前等待 → 注入 → 模型继续）
3. 缓存安全（system 字节不变）
4. 取消等待（cancel_check）
5. 无后台能力降级同步
"""

import sys
import time
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # 任务E单源

from deeparche.core.background import BackgroundRunner
from deeparche.core.context import ContextManager
from deeparche.core.loop import AgentLoop
from deeparche.core.tools import ToolRegistry
from deeparche.core.call_grant import CallGrantError, CallGrantRegistry
from deeparche.core.types import StreamEvent as SE


# ============================================================
# 1. BackgroundRunner 单元
# ============================================================

def test_runner_basic():
    """提交 → 完成 → wait_all 取结果（不重复）；截断生效。"""
    runner = BackgroundRunner(truncate_limit=50)
    tid = runner.submit(lambda x: "结果:" + x, {"x": "hello"})
    assert tid.startswith("bg-")
    time.sleep(0.3)
    assert not runner.has_active()
    outs = runner.wait_all()
    assert len(outs) == 1 and "结果:hello" in outs[0], outs
    assert runner.wait_all() == [], "notified 后不应重复注入"
    print("✅ BackgroundRunner 基础（提交/完成/等待/不重复）")


def test_runner_dict_result_unpacked():
    """结构化（dict）结果解包——文本保留 + 媒体/错误码可见计数（2026-09-14）。

    背景：此前 dict 直接进 truncate_result → TypeError 被吞成任务错误
    （或 f-string 打印丢失语义）——与同步工具路径不一致。
    """
    runner = BackgroundRunner()
    runner.submit(lambda: {"text": "媒体文件已读取",
                           "media": [{"media_base64": "x"}],
                           "error_code": "E_MEDIA"}, {})
    time.sleep(0.3)
    outs = runner.wait_all()
    assert len(outs) == 1, outs
    assert "媒体文件已读取" in outs[0], outs
    assert "E_MEDIA" in outs[0] and "媒体 1 个" in outs[0], outs
    print("✅ 后台结构化结果解包（文本 + 媒体/错误码可见）")


def test_runner_error():
    """异常任务 → error 状态文本（模型可感知）。"""
    runner = BackgroundRunner()
    runner.submit(lambda: (_ for _ in ()).throw(RuntimeError("boom")), {})
    time.sleep(0.3)
    outs = runner.wait_all()
    assert len(outs) == 1 and "完成：错误" in outs[0] and "boom" in outs[0], outs
    print("✅ 后台任务错误路径")


def test_runner_truncate():
    """结果截断（> truncate_limit）。"""
    runner = BackgroundRunner(truncate_limit=20)
    runner.submit(lambda: "x" * 100, {})
    time.sleep(0.3)
    outs = runner.wait_all()
    assert len(outs[0]) < 60 and "truncated" in outs[0], outs
    print("✅ 后台结果截断")


def test_runner_cancel():
    """cancel_check 中断等待（用户 Ctrl+C 语义——不无限挂起）。"""
    runner = BackgroundRunner()
    runner.submit(lambda: time.sleep(5), {})
    cancelled = {"flag": False}
    t0 = time.time()
    outs = runner.wait_all(cancel_check=lambda: cancelled["flag"] or time.time() - t0 > 1.5)
    # 超时路径：cancel_check 在 1.5s 后返回 True → 中断（不返回结果）
    assert time.time() - t0 < 3, "等待应被中断"
    cancelled["flag"] = True  # 取消后任务仍在跑（daemon）——不阻塞
    print("✅ 等待可中断（cancel_check）")


def test_cancel_callback_cascades():
    """级联中断回调（2026-08-18——死锁可终止）：cancel()/cancel_all()/
    停滞检测均调用 cancel_callback——子代理 LLM 流即时中断。"""
    runner = BackgroundRunner()

    # ① cancel(task_id) → 调用回调
    calls = {"n": 0}
    tid = runner.submit(lambda: time.sleep(5), {},
                        cancel_callback=lambda: calls.__setitem__("n", calls["n"] + 1))
    assert runner.cancel(tid) is True
    assert calls["n"] == 1, f"cancel 应级联回调: {calls}"
    assert runner.cancel(tid) is False  # 已取消——不再调
    assert calls["n"] == 1

    # ② cancel_all() → 逐个调用回调
    calls2 = {"n": 0}
    for _ in range(2):
        runner.submit(lambda: time.sleep(5), {},
                      cancel_callback=lambda: calls2.__setitem__("n", calls2["n"] + 1))
    n = runner.cancel_all()
    assert n == 2 and calls2["n"] == 2, f"cancel_all 应逐个级联: {n}/{calls2}"

    # ③ 停滞检测（wait_all 超时）→ 级联回调（软标记不再拖占用并发锁）
    calls3 = {"n": 0}
    runner3 = BackgroundRunner(default_timeout=0.3)
    runner3.submit(lambda: time.sleep(5), {},
                   cancel_callback=lambda: calls3.__setitem__("n", calls3["n"] + 1))
    outs = runner3.wait_all()
    assert calls3["n"] == 1, f"停滞检测应级联回调: {calls3}"
    assert "停滞超时" in outs[0]
    print("✅ 级联中断回调（cancel/cancel_all/停滞检测——死锁可终止）")


# ============================================================
# 2. loop 异步链路
# ============================================================

def _make_async_env():
    """构建异步测试环境：slow（后台 1s）+ fast（同步）工具 + 脚本 LLM。"""
    registry = ToolRegistry()
    registry.add(name="slow", description="慢任务",
                 parameters={"type": "object", "properties": {}, "required": []},
                 fn=lambda: (time.sleep(1) or "慢任务完成"), background=True)
    registry.add(name="fast", description="快任务",
                 parameters={"type": "object", "properties": {}, "required": []},
                 fn=lambda: "快任务完成")

    class AsyncLLM:
        """turn1 调 slow（后台）+ fast；turn2 应看到注入的后台结果并收敛。"""
        def __init__(self):
            self.turn = 0
            self.seen_injected = False

        def stream(self, messages, tools=None, capabilities=None):
            self.turn += 1
            if self.turn == 1:
                yield SE(type="tool_call", tool_call={"id": "c1", "name": "slow", "arguments": {}})
                yield SE(type="tool_call", tool_call={"id": "c2", "name": "fast", "arguments": {}})
                yield SE(type="done")
            else:
                joined = str(messages)
                self.seen_injected = "慢任务完成" in joined
                yield SE(type="text", delta="注入确认:" + str(self.seen_injected))
                yield SE(type="done")

    ctx = ContextManager(system_message="sys-stable")
    runner = BackgroundRunner()
    llm = AsyncLLM()
    loop = AgentLoop(llm=llm, context=ctx, tools=registry, background_runner=runner)
    return loop, ctx, llm


def test_loop_async_chain():
    """后台工具：占位结果 → done 前等待 → 注入 → 模型继续 → 收敛。"""
    loop, ctx, llm = _make_async_env()
    events = list(loop.run_stream("启动"))
    results = [e for e in events if e.type == "tool_result"]
    # 占位结果（fast 同步立即返回；slow 占位）
    placeholders = [r for r in results if "<background_task" in (r.tool_result or "")]
    assert len(placeholders) == 1, f"slow 应为占位，实际 {len(placeholders)}"
    assert "不要轮询或重复此任务" in placeholders[0].tool_result
    # 模型第二轮看到注入并收敛
    texts = [e.delta for e in events if e.type == "text"]
    assert llm.seen_injected, f"模型应看到注入结果，实际文本 {texts}"
    assert any(e.type == "done" for e in events)
    # M1.3b：后台工具必须有 start/end，且 end 只写一次。
    _starts = [e for e in ctx.events if e.kind == "sys_tool_start"
               and e.payload["call_id"] == "c1"]
    _ends = [e for e in ctx.events if e.kind == "sys_tool_end"
             and e.payload["call_id"] == "c1"]
    assert len(_starts) == 1 and len(_ends) == 1, (_starts, _ends)
    assert _ends[0].payload["status"] == "completed"
    assert _ends[0].payload["outcome"] == "applied"
    assert _ends[0].payload["call_uid"] == _starts[0].payload["call_uid"]
    print("✅ loop 异步链路（占位 → 等待 → 注入 → 继续；start/end 一次）")


def test_loop_async_cache_safety():
    """异步链路缓存安全：system 字节不变（红线）。"""
    loop, ctx, _ = _make_async_env()
    before = ctx.build_messages()[0]["content"]
    list(loop.run_stream("启动"))
    assert ctx.build_messages()[0]["content"] == before, "system 变化——红线破坏"
    print("✅ 异步链路 system 字节不变（缓存红线）")


def test_loop_async_placeholder_is_error_false():
    """占位结果 is_error=False（后台启动非错误）。"""
    loop, _, _ = _make_async_env()
    events = list(loop.run_stream("启动"))
    results = [e for e in events if e.type == "tool_result"]
    placeholder = [r for r in results if "<background_task" in (r.tool_result or "")][0]
    assert placeholder.tool_status == "ok"
    print("✅ 占位结果状态 ok（非错误）")


def test_no_runner_degrades_sync():
    """无 BackgroundRunner → background 工具降级同步（行为一致不丢任务）。"""
    registry = ToolRegistry()
    registry.add(name="s2", description="慢任务",
                 parameters={"type": "object", "properties": {}, "required": []},
                 fn=lambda: "同步执行", background=True)
    ctx = ContextManager(system_message="s")
    loop = AgentLoop(llm=None, context=ctx, tools=registry)  # 无 background_runner

    class SyncLLM:
        def __init__(self):
            self.turn = 0

        def stream(self, messages, tools=None, capabilities=None):
            self.turn += 1
            if self.turn == 1:  # 仅第一轮调工具（收敛轮次计数——防 doom loop）
                yield SE(type="tool_call", tool_call={"id": "c1", "name": "s2", "arguments": {}})
            yield SE(type="done")

    loop.llm = SyncLLM()
    events = list(loop.run_stream("x"))
    results = [e for e in events if e.type == "tool_result"]
    assert len(results) == 1 and "同步执行" in results[0].tool_result
    assert "<background_task" not in results[0].tool_result
    print("✅ 无后台能力降级同步")


def test_wait_timeout_stall_detection():
    """停滞检测（2026-08-03——对齐 MiMo ActorWaiter timeout）：超时任务标记
    stalled——主 agent 不永久挂起。"""
    runner = BackgroundRunner(default_timeout=0.3)
    runner.submit(lambda: time.sleep(5), {})
    t0 = time.time()
    outs = runner.wait_all()
    dt = time.time() - t0
    assert dt < 2, f"停滞超时未生效（主 agent 会永久挂起）: {dt:.1f}s"
    assert len(outs) == 1 and "停滞超时" in outs[0], outs
    print("✅ 停滞检测（超时标记 stalled——不永久挂起）")


def test_cancel_task():
    """软取消（2026-08-03——对齐 kilo background.cancel）：结果以取消标记呈现。"""
    runner = BackgroundRunner()
    runner.submit(lambda: time.sleep(5), {})
    assert runner.cancel("bg-1") is True
    outs = runner.wait_all()
    assert "已由用户取消" in outs[0], outs
    assert runner.cancel("bg-1") is False  # 已取消——再次取消 False
    # 不存在任务
    assert runner.cancel("bg-999") is False
    print("✅ 软取消（标记呈现 + 幂等）")


def test_wait_one_and_claim():
    """显式等待（2026-08-04——对齐 MiMo actor wait）：wait_one 阻塞 +
    claim_result 原子取走（notified 防重复）+ 超时路径 + cancel_all 唤醒。"""
    runner = BackgroundRunner()
    tid = runner.submit(lambda: time.sleep(0.3) or "慢任务结果")
    task = runner.wait_one(tid, timeout=5)
    assert task is not None and task.status == "done"
    r = runner.claim_result(tid)
    assert "慢任务结果" in r, r
    assert runner.claim_result(tid) is None  # 已取走（notified 防重复）
    # 超时路径：仍 running
    tid2 = runner.submit(lambda: time.sleep(5), {})
    task2 = runner.wait_one(tid2, timeout=0.2)
    assert task2.status == "running"
    # cancel_all 唤醒 wait_one（终态 error）
    n = runner.cancel_all()
    assert n >= 1, n
    task2b = runner.wait_one(tid2, timeout=2)
    assert task2b.status == "error"
    print("✅ wait_one/claim_result（显式等待 + 原子取走 + 超时 + cancel_all 唤醒）")


def test_background_grant_fence_and_turn_epoch():
    """M1.3a+：后台 grant 结果栅栏；revoke 不注入；begin_turn 后可再提交。"""
    reg = CallGrantRegistry()
    runner = BackgroundRunner()
    started = __import__("threading").Event()
    release = __import__("threading").Event()
    g = reg.issue("bg", {})
    def fn():
        started.set()
        release.wait(5)
        return "LATE-RESULT"
    runner.submit(fn, grant=g)
    assert started.wait(2)
    reg.revoke_all("cancelled")
    release.set()
    time.sleep(0.2)
    assert runner.wait_all() == [], "revoked 后台结果不得注入"
    try:
        reg.issue("bg", {})
    except CallGrantError:
        pass
    else:
        raise AssertionError("revoke_all 后仍可签发后台 grant")
    reg.begin_turn()
    g2 = reg.issue("bg", {})
    tid = runner.submit(lambda: "OK", grant=g2)
    time.sleep(0.2)
    outs = runner.wait_all()
    assert any("OK" in x for x in outs), outs
    print("✅ 后台 grant：取消结果不注入；begin_turn 后可提交")


def test_background_scope_close_fence():
    """scope.close → 后台 grant revoked；结果不注入；兄弟 scope 不受影响。"""
    from deeparche.orch.scope import SessionScope
    p = SessionScope(session_id="p")
    c = p.child(session_id="c")
    rp, rc = CallGrantRegistry(), CallGrantRegistry()
    p.own("call_grants", rp)
    c.own("call_grants", rc)
    runner = BackgroundRunner()
    started = __import__("threading").Event()
    release = __import__("threading").Event()
    gc = rc.issue("bg", {})
    gp = rp.issue("bg", {})
    def fn():
        started.set(); release.wait(5); return "LATE"
    runner.submit(fn, grant=gc)
    assert started.wait(2)
    c.close()
    release.set(); time.sleep(0.2)
    assert runner.wait_all() == []
    assert gp.active and rp.validate(gp), "兄弟 grant 被误撤"
    p.close()
    print("✅ 后台 scope.close 丢弃结果；兄弟隔离")

def test_background_late_after_resume():
    """OUT-000258：resume 后 background 真实结果只走注入，不追 tool_result。"""
    from deeparche.core.types import Part, Turn

    source = ContextManager("S")
    source.add_user("启动")
    source.add_assistant(Turn(role="assistant", parts=[Part(
        type="tool_call", tool_call_id="c1", tool_name="t",
        tool_arguments={})]))
    source.add_tool_result(
        "c1", "t",
        '<background_task id="bg-1">后台执行中——完成后将自动注入结果</background_task>')
    restored = ContextManager.from_events(
        "S", [e.to_dict() for e in source.events])
    assert restored.recover_interrupted_turn() == []
    before = sum(1 for t in restored.turns for p in t.parts
                 if p.type == "tool_result")
    runner = BackgroundRunner()
    runner.submit(lambda: "REAL-BG-RESULT", {})
    outs = runner.wait_all()
    assert outs
    restored.inject("\n".join(outs))
    after = sum(1 for t in restored.turns for p in t.parts
                if p.type == "tool_result")
    assert after == before, "background 真实结果不得成为第二 tool_result"
    restored.add_user("next")
    restored.build_request()
    assert not any(t.role == "tool" and
                   t.parts and t.parts[0].type == "tool_result"
                   for t in restored.turns[3:]), "resume 后不得有孤儿 tool"
    print("✅ background late-after-resume：注入非 tool_result + build 合法")


def test_background_late_after_done():
    """OUT-000257：done 后到达的后台结果不改写 tool_result / 下一轮合法。"""
    class LLM:
        def stream(self, messages, tools=None, capabilities=None):
            yield SE(type="text", delta="ok")
            yield SE(type="done", content="ok")

    runner = BackgroundRunner()
    ctx = ContextManager("S")
    loop = AgentLoop(llm=LLM(), context=ctx, tools=ToolRegistry(),
                     background_runner=runner)
    list(loop.run_stream("go"))
    before = sum(1 for t in ctx.turns for p in t.parts
                 if p.type == "tool_result")
    runner.submit(lambda: "LATE-AFTER-DONE", {})
    outs = runner.wait_all()
    assert any("LATE-AFTER-DONE" in str(x) for x in outs), outs
    after = sum(1 for t in ctx.turns for p in t.parts
                if p.type == "tool_result")
    assert after == before, "后台 late 结果不得变成 tool_result"
    ctx.add_user("next")
    ctx.build_request()
    print("✅ background late-after-done：非 tool_result + 下一轮 build 合法")


if __name__ == "__main__":
    test_runner_basic()
    test_runner_dict_result_unpacked()
    test_runner_error()
    test_runner_truncate()
    test_runner_cancel()
    test_cancel_callback_cascades()
    test_loop_async_chain()
    test_loop_async_cache_safety()
    test_loop_async_placeholder_is_error_false()
    test_no_runner_degrades_sync()
    test_wait_timeout_stall_detection()
    test_cancel_task()
    test_wait_one_and_claim()
    test_background_grant_fence_and_turn_epoch()
    test_background_scope_close_fence()
    test_background_late_after_resume()
    test_background_late_after_done()
    print("\n全部后台任务测试通过 ✅")
