"""崩溃回收测试（2026-09-14——未送达载荷回收 + 错误结果重建 + 有界重试）。

设计依据（`.tasks/PLAN/崩溃回收-20260914.md`）：被端点拒绝的请求从未进入
模型可见前缀——回滚到上次成功送达边界（缓存对齐点）、把未送达载荷剥离、
把失败原因作为工具结果交还模型（模型未见原内容）、有界重发。

覆盖：
- R1 异常分类矩阵（llm/client——拒绝受理=可回收；网络/5xx/鉴权=不可回收）
- R2 回收原语（媒体剥离/文本保留/说明追加/边界语义/用户附件一并处理）
- R3 回合内回收-重发（工具返回媒体 → 请求被拒 → 回收 → 模型见说明 → 成功）
- R4 熔断不锁会话（上限耗尽 → error-abort（非用户取消） → 下一轮正常）
- R5 回归保护（已送达的流中断不回收——媒体保留）
- R6 无可剥离内容 → 不回收（直接错误）
- R7 配置接线（[agent] recycle_max_per_turn：解析 / build_loop / 装配）

运行：python tests/test_recycle.py（项目脚本风格——无 pytest 依赖）
"""

import sys
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402

from deeparche.core.context import ContextManager  # noqa: E402
from deeparche.core.loop import AgentLoop  # noqa: E402
from deeparche.core.tools import ToolRegistry  # noqa: E402
from deeparche.core.types import Part, StreamEvent, Turn, Usage  # noqa: E402


class ScriptedLLM:
    """脚本化假 LLM：每次 .stream() 依序弹出一段事件脚本（锚定测试同款）。"""

    def __init__(self, scripts):
        self.scripts = list(scripts)
        self.calls = []

    def stream(self, messages, tools=None, capabilities=None):
        self.calls.append({"messages": list(messages), "tools": tools})
        script = (self.scripts.pop(0) if self.scripts
                  else [StreamEvent(type="done", content="(no script)")])
        if callable(script):
            script = script()
        for ev in script:
            yield ev


def _reject():
    """端点拒绝（未送达——body 超限类）错误事件（与 llm/client 分类同形）。"""
    return StreamEvent(
        type="error",
        delta=("Stream error: Failed to buffer the request body: "
               "length limit exceeded"),
        extra={"error_code": "request_rejected", "reclaimable": True,
               "status": None})


def _text_tool_call(call_id="c1", name="read_media", path="big.png"):
    return [StreamEvent(type="tool_call", tool_call={
                "id": call_id, "name": name, "arguments": {"path": path}}),
            StreamEvent(type="done", usage=Usage(input_tokens=10,
                                                 output_tokens=1))]


def _final(text):
    return [StreamEvent(type="text", delta=text),
            StreamEvent(type="done", content=text,
                        usage=Usage(input_tokens=5, output_tokens=2))]


def _mk_loop(scripts, *, recycle=None):
    ctx = ContextManager(system_message="sys")
    tools = ToolRegistry()

    @tools.register(name="read_media", description="媒体读取（测试）")
    def read_media(path: str = "x") -> dict:
        return {"text": f"=== {path} (媒体文件) ===",
                "media": [{"media_base64": "A" * 8000, "media_path": path,
                           "mime_type": "image/png"}]}

    @tools.register(name="read_text", description="文本读取（测试）")
    def read_text(path: str = "x") -> str:
        return f"=== {path} (文本) ==="

    llm = ScriptedLLM(scripts)
    # 媒体能力：多模态模型（媒体门控放行——回收场景需要媒体真的进入上下文）
    loop = AgentLoop(llm=llm, context=ctx, tools=tools,
                     capabilities={"modalities": ("text", "image")})
    if recycle is not None:
        loop.recycle_max_per_turn = recycle
    return loop, llm, ctx


def test_r1_classify_matrix():
    """R1 异常分类：拒绝受理（4xx/超限关键词）=可回收；其余不可回收。"""
    from deeparche.llm.client import _classify_llm_exc

    class E(Exception):
        def __init__(self, msg, status=None):
            super().__init__(msg)
            self.status_code = status

    assert _classify_llm_exc(E("Failed to buffer the request body: "
                               "length limit exceeded"))["reclaimable"]
    assert _classify_llm_exc(E("x", 413))["reclaimable"]
    assert _classify_llm_exc(E("x", 400))["reclaimable"]
    assert not _classify_llm_exc(E("connection reset by peer"))["reclaimable"]
    assert not _classify_llm_exc(E("timeout"))["reclaimable"]
    assert not _classify_llm_exc(E("x", 500))["reclaimable"]
    assert not _classify_llm_exc(E("x", 401))["reclaimable"]
    print("✅ R1 异常分类矩阵（拒绝受理=可回收；网络/5xx/鉴权=不可回收）")


def test_r2_context_reclaim_primitive():
    """R2 回收原语：剥离媒体 + 追加说明 + 边界语义（已送达区零改动）。"""
    ctx = ContextManager("sys")
    ctx.add_user("hi")
    ctx.build_messages()
    ctx.mark_delivered()                       # 边界 = 1（user 已送达）
    ctx.add_assistant(Turn(role="assistant", parts=[
        Part(type="tool_call", tool_call_id="c1", tool_name="t",
             tool_arguments={})]))
    ctx.add_tool_result("c1", "t", "原始文本", media_parts=[
        Part(type="media", media_base64="A" * 4000, mime_type="image/png",
             media_path="p.png")])
    ctx.build_messages()                       # 第二次构建（未送达）
    rep = ctx.reclaim_undelivered(note="\n\n[回收说明] 测试")
    assert rep["turns"] == 1 and rep["media"] == 1 and rep["bytes"] == 3000, rep
    assert rep["rewrites"] and rep["rewrites"][0][0] == "c1", rep
    turn = ctx.turns[-1]
    assert all(not p.media_base64 for p in turn.parts), "媒体应剥离"
    assert (turn.parts[0].tool_result or "").startswith("原始文本"), "原文保留"
    assert "[回收说明]" in turn.parts[0].tool_result, "说明追加"
    assert ctx.reclaim_undelivered(note="x")["media"] == 0, "无可剥离 → 零改动"
    # 边界之前（已送达区）不受影响
    assert ctx.turns[0].role == "user" and "回收说明" not in ctx.turns[0].text
    print("✅ R2 回收原语（剥离/说明/边界；已送达区零改动）")


def test_r2b_user_attachment_reclaim():
    """R2b 用户附件未送达：媒体剥离 + 文本追加说明（会话不再卡死）。"""
    ctx = ContextManager("sys")
    ctx.add_user("看这张图", media_parts=[
        Part(type="media", media_base64="B" * 4000, mime_type="image/png")])
    ctx.build_messages()
    rep = ctx.reclaim_undelivered(note="\n\n[回收说明] 附件未送达")
    assert rep["media"] == 1
    assert "[回收说明]" in ctx.turns[0].text
    assert all(not p.media_base64 for p in ctx.turns[0].parts)
    print("✅ R2b 用户附件回收（文本保留 + 说明追加）")


def test_r3_loop_reclaim_and_retry():
    """R3 回合内回收-重发：模型收到失败说明（上下文与日志一致）后成功。"""
    from deeparche.orch.service.stream import StreamSession

    loop, llm, ctx = _mk_loop([
        _text_tool_call("c1"),                 # 工具：读图（含媒体）
        [_reject()],                           # 下一请求被端点拒绝（未送达）
        _final("已改用文本方式"),               # 回收后重发：模型给出终答
    ])
    ss = StreamSession(loop, "读图")
    events = list(ss)
    # 回收提示：结构化 extra（策略 A 的展示依据）+ 文案
    _recycle_events = [e for e in events if e.type == "warn"
                       and (e.extra or {}).get("recycle")]
    assert _recycle_events, [e.type for e in events]
    _r = _recycle_events[0]
    assert _r.extra.get("attempt") == 1 and _r.extra.get("bytes") > 0, _r.extra
    assert "回收" in (_r.delta or ""), _r.delta
    # **位置**：提示紧跟回收时点——位于重试输出之前（不累计到回合末）
    _first_recycle_idx = events.index(_r)
    _retry_text_idx = next(i for i, e in enumerate(events)
                           if e.type == "text" and e.delta == "已改用文本方式")
    assert _first_recycle_idx < _retry_text_idx, "回收提示应在重试输出之前（就地）"
    assert events[-1].type == "done", events[-1].type
    assert events[-1].content == "已改用文本方式"
    # 模型第三次调用（重发）收到的 messages 含回收说明（tool 消息）
    assert "[回收说明]" in str(llm.calls[-1]["messages"]), "模型应看到失败说明"
    # 上下文工具轮媒体已剥离
    tool_turns = [t for t in ctx.turns if t.role == "tool"]
    assert tool_turns and all(not p.media_base64 for p in tool_turns[-1].parts)
    # 落盘日志同步（SessionLog 改写 + 错误码）
    entry = [e for e in ss.log.to_list() if e.get("role") == "tool"][-1]
    assert "[回收说明]" in entry["content"], entry
    assert entry.get("error_code") == "result_reclaimed", entry
    assert loop.last_abort_reason is None, "回收成功后不得标记错误终止"
    print("✅ R3 回合内回收-重发（模型见说明；上下文与落盘一致）")


def test_r4_breaker_keeps_session_usable():
    """R4 熔断：上限耗尽 → error-abort（非用户取消）→ 下一轮正常（不锁会话）。"""
    # 参数逐次变化——避开 doom-loop 阈值（测试目标是回收预算，不是 doom）
    loop, llm, ctx = _mk_loop([
        _text_tool_call("c1", path="p1.png"), [_reject()],    # 回收 1
        _text_tool_call("c2", path="p2.png"), [_reject()],    # 回收 2（上限 2）
        _text_tool_call("c3", path="p3.png"), [_reject()],    # 熔断
        _text_tool_call("c4", path="p4.png"), _final("恢复"),  # 下一轮：正常完成
    ], recycle=2)
    events = list(loop.run_stream("读图"))
    assert any(e.type == "error" for e in events), "应有错误事件"
    assert loop.last_abort_reason == "recycle_exhausted", loop.last_abort_reason
    # 回收提示各出现（2 次）
    warns = [e for e in events if e.type == "warn" and "回收" in (e.delta or "")]
    assert len(warns) == 2, [w.delta for w in warns]
    # 会话可继续：同一 loop 再跑一轮成功
    events2 = list(loop.run_stream("继续"))
    assert events2[-1].type == "done" and events2[-1].content == "恢复"
    assert loop.last_abort_reason is None, "新回合应复位终止原因"
    print("✅ R4 熔断不锁会话（recycle_exhausted → 下一轮正常）")


def test_r5_delivered_error_not_reclaimed():
    """R5 回归保护：已产出事件的流中断（已送达）绝不回收——媒体保留。"""
    loop, llm, ctx = _mk_loop([
        _text_tool_call("c1"),
        [StreamEvent(type="text", delta="部分"), _reject()],  # 有事件 → 已送达
    ])
    events = list(loop.run_stream("读图"))
    assert any(e.type == "error" for e in events)
    assert loop.last_abort_reason == "llm_error", loop.last_abort_reason
    tool_turns = [t for t in ctx.turns if t.role == "tool"]
    assert any(p.media_base64 for p in tool_turns[-1].parts), \
        "已送达内容不得回收（媒体保留）"
    print("✅ R5 回归保护（已送达的流中断不回收）")


def test_r6_rejected_without_payload_not_reclaimed():
    """R6 无可剥离内容：拒绝但无媒体 → 不回收（直接错误，reason 明确）。"""
    loop, llm, ctx = _mk_loop([
        _text_tool_call("c1", name="read_text", path="a.txt"),
        [_reject()],
    ])
    events = list(loop.run_stream("读文本"))
    assert any(e.type == "error" for e in events)
    assert loop.last_abort_reason == "recycle_no_payload", loop.last_abort_reason
    assert not any(e.type == "warn" and "回收" in (e.delta or "")
                   for e in events), "无可剥离不应发回收提示"
    print("✅ R6 无可剥离不回收（recycle_no_payload）")


def test_r7_config_wiring():
    """R7 配置接线：[agent] recycle_max_per_turn → 解析 → build_loop → 装配。"""
    from deeparche.core.loop import DEFAULT_RECYCLE_MAX_PER_TURN
    from deeparche.orch.bootstrap import build_loop
    from deeparche.product.orch.config import resolve_session_config

    cfg_default = resolve_session_config({})
    assert cfg_default.recycle_max_per_turn is None, "缺省 = 内核默认"
    cfg_three = resolve_session_config(
        {"agent": {"recycle_max_per_turn": 3}})
    assert cfg_three.recycle_max_per_turn == 3
    cfg_off = resolve_session_config({"agent": {"recycle_max_per_turn": 0}})
    assert cfg_off.recycle_max_per_turn == 0
    try:
        resolve_session_config({"agent": {"recycle_max_per_turn": -1}})
        raise AssertionError("负值应报错")
    except ValueError:
        pass
    # 内核默认值（域代码单源）
    loop0 = build_loop(llm=None, context=ContextManager("s"),
                       tools=ToolRegistry())
    assert loop0.recycle_max_per_turn == DEFAULT_RECYCLE_MAX_PER_TURN
    assert loop0.recycle_enabled is True
    # 编排接口透传（None = 保持内核默认；0 = 禁用）
    loop1 = build_loop(llm=None, context=ContextManager("s"),
                       tools=ToolRegistry(), recycle_enabled=False,
                       recycle_max_per_turn=0)
    assert loop1.recycle_max_per_turn == 0 and loop1.recycle_enabled is False
    loop2 = build_loop(llm=None, context=ContextManager("s"),
                       tools=ToolRegistry(), recycle_max_per_turn=5)
    assert loop2.recycle_max_per_turn == 5 and loop2.recycle_enabled is True
    print("✅ R7 配置接线（[agent] → 解析 → build_loop；0=禁用）")


def test_r8_recycle_notice_policy():
    """R8 回收提示策略（策略 A——2026-09-15 用户定稿）。

    就地输出（调用方在事件到场时打印）；compact 静默；verbose 详细；
    默认仅首次；非回收类不接管（走通用 warn 渲染）。
    """
    from deeparche.product.cli.consume import _recycle_notice

    first = {"recycle": True, "attempt": 1, "max": 2, "bytes": 5000}
    second = {"recycle": True, "attempt": 2, "max": 2, "bytes": 5000}
    assert _recycle_notice({}, "normal") is None, "非回收类不接管"
    assert _recycle_notice(first, "compact") is None, "compact 静默"
    assert _recycle_notice(second, "compact") is None
    t1 = _recycle_notice(first, "normal")
    assert t1 and "回收" in t1, t1
    assert _recycle_notice(second, "normal") is None, "默认仅首次"
    tv = _recycle_notice(second, "verbose")
    assert tv and "2/2" in tv and "4KB" in tv, tv
    print("✅ R8 回收提示策略（compact 静默 / verbose 详细 / 默认仅首次）")


if __name__ == "__main__":
    setup_stdout()
    for fn in (test_r1_classify_matrix,
               test_r2_context_reclaim_primitive,
               test_r2b_user_attachment_reclaim,
               test_r3_loop_reclaim_and_retry,
               test_r4_breaker_keeps_session_usable,
               test_r5_delivered_error_not_reclaimed,
               test_r6_rejected_without_payload_not_reclaimed,
               test_r7_config_wiring,
               test_r8_recycle_notice_policy):
        fn()
    print("崩溃回收测试通过 ✅")
