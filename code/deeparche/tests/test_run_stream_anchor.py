"""AgentLoop.run_stream 行为锚定测试（2026-08-26 审计任务A 前置锚定）。

W2 2026-09-24 有意扩展：loop 每次 LLM 调用（done.usage 时点）**额外**产出
`usage` 事件（step 级成本单源——core/loop.py `_stream_consume_llm`；
orch StreamSession 消费为 WAL cost 记录，不产出 DisplayEvent）。本文件
锚定已随该扩展更新（usage 插入位置见各用例）。

G1-G3 2026-12-13 有意扩展：assistant 事件 durable 后**额外**产出
`step_ready`（引用 event_id/step_index + 单次 usage；无成本计算），
对应序列已同步更新。

目的：run_stream 是 645 行单生成器，拆分前先用事件序列快照锁定行为——
拆分必须逐字节保持以下序列不变（纯移动重构的行为等价验收基线）。

覆盖场景：
- S1 纯文本回合（text → done）
- S2 推理+正文回合（reasoning → reasoning 无 end 标记事件？——核心层仅产
  reasoning/text/tool_call/done/error；end 由 api 层派生）
- S3 工具调用往返（tool_call → 执行 → tool_result(ok) → 二轮 text → done；
  usage 跨调用累计；assistant 轮含 tool_call 片段）
- S4 安全拒绝路径（deny → tool_result(error, PERMISSION_DENIED)，零执行）
- S5 流中取消（部分产出入库 + done(CANCELLED_MARKER)）
- S6 压缩事件对（compaction start/end 成对 + 未压缩也无感轮空）
- S6b 估算 usage 守卫（0.8.0——不写 api_input + warn 一次）
- S7 doom loop 强制终止（warn 先行 → force_end 合成配对结果）
- S8 max_turns 耗尽 H4 出口（警告提前量 + 最终 done(max_turns_reached)）
- S9 LLM error 事件透传 + usage 并入 + done(CANCELLED_MARKER)

运行：python tests/test_run_stream_anchor.py（项目脚本风格——无 pytest 依赖）
"""

import sys
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # 任务E单源

from deeparche.core.context import ContextManager
from deeparche.core.errors import PERMISSION_DENIED
from deeparche.core.loop import DEFAULT_LOOP_MESSAGES, AgentLoop
from deeparche.core.tools import ToolRegistry
from deeparche.core.types import CANCELLED_MARKER, Part, StreamEvent, Turn, Usage


class ScriptedLLM:
    """脚本化假 LLM：每次 .stream() 依序弹出一段事件脚本。"""

    def __init__(self, scripts):
        self.scripts = list(scripts)
        self.calls = []

    def stream(self, messages, tools=None, capabilities=None):
        self.calls.append({"messages": list(messages), "tools": tools})
        script = self.scripts.pop(0)
        if callable(script):
            script = script()
        for ev in script:
            yield ev


def _mk_loop(scripts, *, tools_registry=None, **kw):
    ctx = ContextManager(system_message="sys")
    tools = tools_registry if tools_registry is not None else ToolRegistry()
    llm = ScriptedLLM(scripts)
    loop = AgentLoop(llm=llm, context=ctx, tools=tools, **kw)
    llm._loop = loop  # 取消场景经此置位
    return loop, llm, ctx


def _types(events):
    return [(e.type, getattr(e, "delta", None)) for e in events]


def test_s1_text_only():
    """S1 纯文本回合：text 增量透传 + done 携带 content 与 usage。"""
    scripts = [[StreamEvent(type="text", delta="你好"),
                StreamEvent(type="done", content="你好",
                            usage=Usage(input_tokens=10, output_tokens=2))]]
    loop, _, ctx = _mk_loop(scripts)
    events = list(loop.run_stream("hi"))
    seq = _types(events)
    assert seq == [("text", "你好"), ("usage", None),
                   ("step_ready", None), ("done", None)], f"S1 序列漂移: {seq}"
    assert events[-1].content == "你好"
    assert events[-1].usage.output_tokens == 2
    # 上下文入库：user + assistant(text)
    roles = [t.role for t in ctx.turns]
    assert roles == ["user", "assistant"], f"S1 入库异常: {roles}"
    print("✅ S1 纯文本回合锚定")


def test_s2_reasoning_then_text():
    """S2 推理+正文：reasoning 增量透传（内核不产 reasoning_end——api 层派生）。"""
    scripts = [[StreamEvent(type="reasoning", delta="想"),
                StreamEvent(type="reasoning", delta="考"),
                StreamEvent(type="text", delta="答案"),
                StreamEvent(type="done", content="答案",
                            usage=Usage(input_tokens=5, output_tokens=3))]]
    loop, _, ctx = _mk_loop(scripts)
    events = list(loop.run_stream("q"))
    seq = _types(events)
    assert seq == [("reasoning", "想"), ("reasoning", "考"),
                   ("text", "答案"), ("usage", None),
                   ("step_ready", None), ("done", None)], f"S2 序列漂移: {seq}"
    assert ctx.turns[-1].has_reasoning
    # Part.text 属性不适用 reasoning？实测：reasoning 增量 join("") 成单一 Part
    assert ctx.turns[-1].reasoning_text == "想考"
    print("✅ S2 推理+正文锚定")


def test_s3_tool_roundtrip_usage_accumulate():
    """S3 工具往返：跨两次 LLM 调用 usage 累计、结果 ok、上下文片段完整。"""
    tc = {"name": "echo_tool", "arguments": {"x": 1}}

    def second():
        return [StreamEvent(type="text", delta="完成"),
                StreamEvent(type="done", content="完成",
                            usage=Usage(input_tokens=100, output_tokens=5))]

    scripts = [
        [StreamEvent(type="tool_call", tool_call=tc),
         StreamEvent(type="done", content="", finish_reason="tool_calls",
                     usage=Usage(input_tokens=50, output_tokens=3))],
        second,
    ]
    reg = ToolRegistry()
    reg.add(name="echo_tool", description="d", parameters={"type": "object"},
            fn=lambda x="": f"E:{x}")
    loop, llm, ctx = _mk_loop(scripts, tools_registry=reg)
    events = list(loop.run_stream("use tool"))
    kinds = [(e.type, e.tool_status) for e in events]
    assert kinds == [("tool_call", None), ("usage", None),
                     ("step_ready", None), ("tool_result", "ok"),
                     ("text", None), ("usage", None),
                     ("step_ready", None), ("done", None)], \
        f"S3 序列漂移: {kinds}"
    tr = next(e for e in events if e.type == "tool_result")
    assert tr.tool_result.startswith("E:")
    # usage 累计（第二次 input 100 > 首次 50——总应为两者之和）
    final = events[-1]
    assert final.usage.input_tokens == 150 and final.usage.output_tokens == 8
    # 单次 usage 旁路
    assert final.extra["last_call_usage"].input_tokens == 100
    # 上下文：user / assistant(tool_call) / user(tool_result占位由 add_tool_result 实现)
    flat_parts = [(p.type) for t in ctx.turns for p in t.parts]
    assert "tool_call" in flat_parts and "tool_result" in flat_parts
    # 两次调用都收到 tools schema
    assert llm.calls[0]["tools"] and llm.calls[1]["tools"]
    print("✅ S3 工具往返+usage累计锚定")


def test_s4_safety_deny_no_execute():
    """S4 安全拒绝：PERMISSION_DENIED 结构化码、工具函数不被执行。"""
    executed = []
    reg = ToolRegistry()
    reg.add(name="boom", description="d", parameters={"type": "object"},
            fn=lambda: executed.append(1) or "R")
    scripts = [
        [StreamEvent(type="tool_call",
                     tool_call={"name": "boom", "arguments": {}}),
         StreamEvent(type="done", content="", usage=Usage(output_tokens=1))],
        [StreamEvent(type="text", delta="知道了"),
         StreamEvent(type="done", content="知道了")],
    ]
    loop, _, ctx = _mk_loop(
        scripts, tools_registry=reg,
        safety_checker=lambda name, resources: ("deny", "测试拒绝"))
    events = list(loop.run_stream("go"))
    assert executed == [], "S4 拒绝后不应执行工具"
    kinds = [(e.type, e.tool_status, e.error_code) for e in events
             if e.type in ("tool_call", "tool_result")]
    assert kinds[0] == ("tool_call", None, None), kinds
    assert kinds[1] == ("tool_result", "error", PERMISSION_DENIED), kinds
    stored = [p.tool_result for t in ctx.turns for p in t.parts
              if p.type == "tool_result"]
    assert any(s and "safety policy" in s for s in stored)
    print("✅ S4 安全拒绝路径锚定")


def test_s5_cancel_mid_stream_partial_saved():
    """S5 流中取消：首个增量保留、取消合成 done(CANCELLED_MARKER)、部分内容入库。"""
    text_ev = StreamEvent(type="text", delta="部分")

    def gen():
        yield text_ev
        # 第二个事件前用户取消（模拟 Ctrl+C 时序）
        ScriptedLLM_holder["loop"].cancel()
        yield StreamEvent(type="text", delta="不应出现")
        yield StreamEvent(type="done", content="不应出现")

    ScriptedLLM_holder = {}
    llm_probe = {}

    class CancelLLM:
        def stream(self, messages, tools=None, capabilities=None):
            llm_probe["loop"].cancel() if llm_probe.get("after_first") else None
            for ev in gen():
                yield ev

    # 直接构造：stream 内部第一块产出后即 cancel
    class CancelAfterFirst:
        loop_ref = None

        def stream(self, messages, tools=None, capabilities=None):
            yield StreamEvent(type="text", delta="部分")
            type(self).loop_ref.cancel()
            yield StreamEvent(type="text", delta="丢弃")
            yield StreamEvent(type="done", content="丢弃")

    ctx = ContextManager(system_message="")
    reg = ToolRegistry()
    llm = CancelAfterFirst()
    loop = AgentLoop(llm=llm, context=ctx, tools=reg)
    CancelAfterFirst.loop_ref = loop
    events = list(loop.run_stream("hi"))
    deltas = [e.delta for e in events if e.type == "text"]
    assert deltas == ["部分"], f"S5 应只透传首块: {deltas}"
    done = events[-1]
    assert done.type == "done" and done.content == CANCELLED_MARKER
    # 部分文本入库（取消数据保存语义）
    texts = "".join(p.text or "" for p in ctx.turns[-1].parts) if ctx.turns else ""
    assert "部分" in texts, f"S5 中间产物应入库: {texts!r}"
    print("✅ S5 流中取消锚定")


def test_s6_compaction_event_pair_and_notice():
    """S6 压缩事件对：start/end 成对（未触发轮空）、触发轮 notice 紧随 end。"""
    class FakeCompaction:
        api_input = None
        #: 内核契约：压缩成功 ⇒ 必给出视图坐标（`last_compaction`）——
        #: 展示层据此落盘，**不得**用 `len(messages_log)` 反推
        #: （2026-10-18 根本修复；自动压缩发生在轮次进行中，存储此刻为空）
        last_compaction = None

        def __init__(self):
            self.calls = 0

        def maybe_compact(self, turns):
            self.calls += 1
            if self.calls < 2:
                return None
            marker = Turn(role="user", parts=[Part(
                type="text",
                text="<compaction-summary id='x'>摘要</compaction-summary>")])
            # Phase 3a：durable 压缩必须给出纯摘要 + 窗口引用
            # （summary 非空；tail 覆盖当前在途回合）。
            self.last_compaction = {"index": 1, "source": "model",
                                    "summary": "摘要",
                                    "tail_start_id": turns[0].event_id,
                                    "pinned_ids": [], "prefix_ids": [],
                                    # 视图锚点 = 标记位置 + tail_count（2026-10-19）
                                    "tail_count": 0,
                                    "pinned_msgs": []}
            return [marker] + list(turns)

    fc = FakeCompaction()
    # 第一轮必须调工具 → 循环进入第二轮（压缩在每轮 LLM 调用前判定）
    scripts = [
        [StreamEvent(type="tool_call",
                     tool_call={"name": "et2", "arguments": {}}),
         StreamEvent(type="done", content="", usage=Usage(input_tokens=20000))],
        [StreamEvent(type="text", delta="二"),
         StreamEvent(type="done", content="二")],
    ]
    reg = ToolRegistry()
    reg.add(name="et2", description="d", parameters={"type": "object"}, fn=lambda: "r")
    loop, _, ctx = _mk_loop(scripts, tools_registry=reg, compaction=fc)
    events = list(loop.run_stream("q"))
    kinds = [e.type for e in events]
    # 期望：[c,c] 轮1空转对 + tool_call/tool_result + [c,c] 轮2触发对 +
    # text('二') + done
    # 2026-10-17（存储 role 体系）：压缩的**用户可见提示**改走**内部记录**
    # 通道（模型不可见）⇒ loop **不再**发 `text(notice)` 事件（此前它并入
    # assistant 正文 ⇒ 模型可见 + 改文案会动缓存 + 重放与卡片重复）。
    assert kinds[:2] == ["compaction", "compaction"], kinds
    assert kinds[2:6] == ["tool_call", "usage", "step_ready",
                          "tool_result"], kinds
    assert kinds[6:8] == ["compaction", "compaction"], f"S6 两对事件: {kinds}"
    assert kinds[8] == "text" and events[8].delta == "二", kinds
    assert kinds[-1] == "done"
    # api_input 回写实计 input（压缩全实计化 A1）
    assert fc.api_input == 20000
    print("✅ S6 压缩事件对锚定")


def test_s6b_estimated_usage_guard():
    """S6b 单轨守卫（0.8.0）：估算 usage 不写 api_input——可见 warn 一次。"""
    class FakeCompaction:
        api_input = None

        def maybe_compact(self, turns):
            return None

    fc = FakeCompaction()
    scripts = [
        [StreamEvent(type="text", delta="一"),
         StreamEvent(type="done", content="一",
                     usage=Usage(input_tokens=99999, estimated=True))],
        [StreamEvent(type="text", delta="二"),
         StreamEvent(type="done", content="二",
                     usage=Usage(input_tokens=88888, estimated=True))],
    ]
    loop, _, ctx = _mk_loop(scripts, compaction=fc)
    ev1 = list(loop.run_stream("q1"))
    ev2 = list(loop.run_stream("q2"))
    assert fc.api_input is None, "估算 usage 不得进入压缩决策（单轨）"
    w1 = [e for e in ev1 if e.type == "warn"]
    w2 = [e for e in ev2 if e.type == "warn"]
    assert len(w1) == 1 and "压缩判定暂停" in w1[0].delta, _types(ev1)
    assert len(w2) == 0, "提示只发一次（每 loop）"
    print("✅ S6b 估算 usage 守卫（不决策 + 提示一次）")


def test_s7_doom_loop_warn_then_force_end():
    """S7 doom loop：warn 文本先行 → force_end 合成 error 结果 + 停止公告。"""
    reg = ToolRegistry()
    reg.add(name="same", description="d", parameters={"type": "object"},
            fn=lambda **kw: "R")
    tc = {"name": "same", "arguments": {"k": 1}}
    rounds = [
        [StreamEvent(type="tool_call", tool_call=dict(tc)),
         StreamEvent(type="done", content="")],
        [StreamEvent(type="tool_call", tool_call=dict(tc)),
         StreamEvent(type="done", content="")],
    ]
    loop, _, _ = _mk_loop(rounds, tools_registry=reg,
                          doom_loop_warn_threshold=1,
                          doom_loop_force_end_threshold=2)
    events = list(loop.run_stream("loop"))
    kinds = [e.type for e in events]
    # 实测序列：r1[tool_call, text(warn), tool_result(ok)] +
    # r2[tool_call, tool_result(error·force), text(停止公告), done]
    assert kinds == ["tool_call", "text", "tool_result", "tool_call",
                     "tool_result", "text", "done"], f"S7 实际序列: {kinds}"
    # warn 在第一轮 tool_result 前；force 补 error 结果（配对完整）
    warn_ev = events[1]
    assert warn_ev.delta == DEFAULT_LOOP_MESSAGES["doom_loop_warning"].format(
        name="same", count=1, limit=2)
    err_results = [e for e in events if e.type == "tool_result" and e.tool_status == "error"]
    assert len(err_results) == 1, "S7 force 端应补 error 结果（配对完整）"
    stopped_done = events[-1]
    assert stopped_done.type == "done"
    assert stopped_done.content == DEFAULT_LOOP_MESSAGES["doom_loop_force"].format(
        name="same", count=2), f"S7 force 文案: {stopped_done.content!r}"
    print("✅ S7 doom loop 锚定")


def test_s8_max_turns_exhaustion_h4():
    """S8 H4 出口：警告提前量 + 自然耗尽时显式 done(max_turns_reached)。"""
    reg = ToolRegistry()
    reg.add(name="et", description="d", parameters={"type": "object"}, fn=lambda: "r")
    scripts = []
    for _ in range(4):
        scripts.append([StreamEvent(type="tool_call",
                                    tool_call={"name": "et", "arguments": {"n": 1}}),
                        StreamEvent(type="done", content="",
                                    usage=Usage(input_tokens=1))])
    loop, _, ctx = _mk_loop(scripts, tools_registry=reg, max_turns=3)
    events = list(loop.run_stream("go"))
    expected_warn = DEFAULT_LOOP_MESSAGES["max_turns_warning"].format(max_turns=3)
    # B2 2026-09-12（事件分级）：警告走 "warn"（此前 error）
    warns = [e for e in events if e.type == "warn" and e.delta == expected_warn]
    assert warns, f"S8 轮次警告缺失: {[ (e.type, e.delta) for e in events if e.type=='warn']}"
    # 提前量 2 → 警告在 turn index 1 开始处（警告后紧跟该轮 tool_call）
    expected_final = DEFAULT_LOOP_MESSAGES["max_turns_reached"].format(max_turns=3)
    finals = [e for e in events if e.type == "done" and e.content == expected_final]
    assert finals, f"S8 H4 显式出口缺失: {[e.type for e in events]}"
    # usage 为累计（3 次调用 × input 1；第 4 段脚本不应被消费）
    assert finals[-1].usage.input_tokens == 3
    print("✅ S8 max_turns H4 出口锚定")


def test_s9_llm_error_passthrough_usage_merge():
    """S9 LLM error 事件：透传 + usage 并入 + done(CANCELLED_MARKER)。"""
    scripts = [
        [StreamEvent(type="text", delta="片"),
         StreamEvent(type="error", delta="上游断流",
                     usage=Usage(input_tokens=77, output_tokens=1)),
         ],
        [StreamEvent(type="text", delta="不应到达"),
         StreamEvent(type="done", content="不应到达")],
    ]
    loop, _, _ = _mk_loop(scripts)
    events = list(loop.run_stream("q"))
    errs = [e for e in events if e.type == "error"]
    assert errs and errs[0].delta == "上游断流"
    done = events[-1]
    assert done.type == "done" and done.content == CANCELLED_MARKER
    assert done.usage.input_tokens == 77, f"S9 usage 并入: {done.usage}"
    assert done.extra["last_call_usage"] is None or isinstance(done.extra["last_call_usage"], Usage)
    print("✅ S9 error 透传锚定")


if __name__ == "__main__":
    tests = [
        test_s1_text_only,
        test_s2_reasoning_then_text,
        test_s3_tool_roundtrip_usage_accumulate,
        test_s4_safety_deny_no_execute,
        test_s5_cancel_mid_stream_partial_saved,
        test_s6_compaction_event_pair_and_notice,
        test_s6b_estimated_usage_guard,
        test_s7_doom_loop_warn_then_force_end,
        test_s8_max_turns_exhaustion_h4,
        test_s9_llm_error_passthrough_usage_merge,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    if failed:
        print(f"\n锚定测试: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\nrun_stream 锚定测试全部通过 ✅（{len(tests)} 项）")
