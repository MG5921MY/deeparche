"""消息组装协议测试（0.6.1——并行工具调用单条 assistant 消息）。

背景（开发者模拟测试暴露）：多工具调用被写成多条 assistant 消息——
resume 重放触发 API 400 "insufficient tool messages following
tool_calls"（DeepSeek/OpenAI 协议：assistant.tool_calls 后必须紧跟全部
对应 tool 响应）。

覆盖：
- SessionLog 写入合并（同响应并行调用一条 assistant；结果后新开一条）
- Context 公共投影协议形状（并行调用单条 assistant → 单 turn）
- build_messages 协议形状（不存在"assistant(tool_calls) 后非 tool"）
- 媒体批内延后（0.7.1——并行工具媒体不打断连续 tool 响应）
- 压缩组边界（路线 B——trim 通道已删除；压缩不切工具批次）
"""

import sys
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402


def test_sessionlog_merges_parallel_calls():
    """SessionLog：同响应并行工具调用合并；工具结果后新开 assistant。"""
    from deeparche.orch.log import SessionLog

    log = SessionLog()
    log.append_user("hi")
    log.append_tool_call("c1", "t1", {"a": 1}, reasoning="r")
    log.append_tool_call("c2", "t2", {"b": 2})
    log.append_tool_result("c1", "t1", "ok1")
    log.append_tool_result("c2", "t2", "ok2")
    log.append_assistant("done")
    entries = log.to_list()
    assistants = [e for e in entries
                  if e["role"] == "assistant" and e.get("tool_calls")]
    assert len(assistants) == 1, "同响应并行调用应合并为一条 assistant"
    assert [c["id"] for c in assistants[0]["tool_calls"]] == ["c1", "c2"]
    idx = entries.index(assistants[0])
    assert [entries[idx + 1]["role"], entries[idx + 2]["role"]] == ["tool", "tool"]
    assert entries[idx + 1]["tool_call_id"] == "c1"

    # 工具结果之后的新调用 → 新开 assistant（不误并）
    log2 = SessionLog()
    log2.append_tool_call("x1", "t", {})
    log2.append_tool_result("x1", "t", "r")
    log2.append_tool_call("x2", "t", {})
    assert len([e for e in log2.to_list() if e.get("tool_calls")]) == 2
    print("✅ SessionLog：并行调用合并 + 结果后新开消息")


def test_context_projection_protocol_shape():
    """公共 Context 投影：并行调用单 turn + 协议形状（不碰私有 helper）。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.types import Part, Turn

    ctx = ContextManager(system_message="s")
    ctx.add_user("q")
    ctx.add_assistant(Turn(role="assistant", parts=[
        Part(type="reasoning", text="r"),
        Part(type="tool_call", tool_call_id="c1", tool_name="t1",
             tool_arguments={}),
        Part(type="tool_call", tool_call_id="c2", tool_name="t2",
             tool_arguments={}),
    ]))
    ctx.add_tool_result("c1", "t1", "ok")
    ctx.add_tool_result("c2", "t2", "ok")
    ctx.add_assistant(Turn(role="assistant", parts=[
        Part(type="text", text="done")]))
    ctx.add_user("q2")

    turns = ctx.turns
    assistants = [t for t in turns if t.role == "assistant"]
    assert len(assistants) == 2, [t.role for t in turns]
    calls = [p for p in assistants[0].parts if p.type == "tool_call"]
    assert [p.tool_call_id for p in calls] == ["c1", "c2"], \
        "并行调用应落在同一 turn"

    msgs = ctx.build_messages()
    for a, b in zip(msgs, msgs[1:]):
        if a.get("role") == "assistant" and a.get("tool_calls"):
            assert b.get("role") == "tool", \
                f"协议违规: assistant(tool_calls) 后是 {b.get('role')}"
    print("✅ Context 公共投影：并行调用单 turn + 协议形状校验")


def test_media_batch_deferral():
    """0.7.1 修复：媒体合成 user 消息按连续 tool 段延后（不打断并行响应）。

    实况背景（2026-09-13 Blender 会话 400）：并行读两张图 → 媒体消息插在
    两条 tool 响应之间 → DeepSeek "insufficient tool messages" 直接 400。
    修复后：tool 响应保持连续，媒体合并为整段之后的一条 user 消息。
    """
    from deeparche.core.context import ContextManager, assert_tool_pairing
    from deeparche.core.types import Part, Turn

    def media(i: int) -> list[Part]:
        return [Part(type="media", media_base64=f"b64-{i}", mime_type="image/png",
                     media_path=f"img{i}.png")]

    def build(media_on: set, n: int = 2):
        ctx = ContextManager(system_message="s")
        ctx.add_user("u")
        turn = Turn(role="assistant", parts=[])
        for i in range(n):
            turn.parts.append(Part(type="tool_call", tool_call_id=f"c{i}",
                                   tool_name="fake_read", tool_arguments={}))
        ctx.add_assistant(turn)
        for i in range(n):
            ctx.add_tool_result(f"c{i}", "fake_read", f"r{i}",
                                media_parts=media(i) if i in media_on else None)
        return ctx.build_messages()

    for media_on in ({0}, {0, 1}, {1}, set()):
        msgs = build(media_on)
        # 出口只断言不修复：任意媒体分布都必须直接产出合法协议形状
        assert_tool_pairing(msgs)
        n = 2
        assert msgs[0]["role"] == "system" and msgs[1]["role"] == "user"
        a = msgs[2]
        assert a["role"] == "assistant" and len(a["tool_calls"]) == n
        assert [m["role"] for m in msgs[3:3 + n]] == ["tool"] * n, msgs
        tail = msgs[3 + n:]
        if media_on:
            assert len(tail) == 1 and tail[0]["role"] == "user", msgs
            blocks = tail[0]["content"]
            assert blocks[0]["text"] == "[Attached media from tool result]"
            assert sum(1 for b in blocks if b.get("type") == "media") == len(media_on)
        else:
            assert not tail, msgs
    print("✅ 媒体批内延后：任意分布（首/全/末/无）均保持连续 tool 响应")


def _tool(cid: str, name: str = "t1", content: str = "ok") -> dict:
    return {"role": "tool", "tool_call_id": cid, "name": name,
            "content": content}


def _two_calls() -> dict:
    return {"role": "assistant", "content": None,
            "tool_calls": [
                {"id": "c1", "type": "function",
                 "function": {"name": "t1", "arguments": "{}"}},
                {"id": "c2", "type": "function",
                 "function": {"name": "t2", "arguments": "{}"}}]}


def test_assert_tool_pairing_accepts_valid():
    """合法形状（同批连续 1:1）——纯断言通过。"""
    from deeparche.core.context import assert_tool_pairing

    good = [{"role": "user", "content": "q"}, _two_calls(),
            _tool("c1"), _tool("c2")]
    assert_tool_pairing(good)
    print("✅ assert_tool_pairing：合法形状通过")


def test_assert_tool_pairing_accepts_out_of_order():
    """同批响应顺序可与调用顺序不同（后台完成顺序）——只要求 1:1 连续。"""
    from deeparche.core.context import assert_tool_pairing

    assert_tool_pairing([{"role": "user", "content": "q"}, _two_calls(),
                         _tool("c2"), _tool("c1")])
    print("✅ assert_tool_pairing：同批乱序响应通过（1:1 连续即可）")


def test_assert_tool_pairing_rejects_interleaved():
    """批内插队（user/assistant）——直接失败（不静默修复）。"""
    from deeparche.core.context import assert_tool_pairing

    bad = [{"role": "user", "content": "q"}, _two_calls(),
           _tool("c1"), {"role": "user", "content": "插队"}, _tool("c2")]
    try:
        assert_tool_pairing(bad)
    except ValueError as exc:
        assert "插队" in str(exc), exc
    else:
        raise AssertionError("批内插队必须失败")
    print("✅ assert_tool_pairing：批内插队被拒（不静默修复）")


def test_assert_tool_pairing_rejects_orphan():
    """孤立 tool（无 assistant(tool_calls) 锚点）——直接失败。"""
    from deeparche.core.context import assert_tool_pairing

    try:
        assert_tool_pairing([_tool("x9", "t9", "lonely")])
    except ValueError as exc:
        assert "孤立" in str(exc), exc
    else:
        raise AssertionError("孤立 tool 必须失败")
    print("✅ assert_tool_pairing：孤立 tool 被拒")


def test_assert_tool_pairing_rejects_missing():
    """缺响应——直接失败（不再合成 repaired 响应）。"""
    from deeparche.core.context import assert_tool_pairing

    try:
        assert_tool_pairing([_two_calls(), _tool("c1")])
    except ValueError as exc:
        assert "缺少响应" in str(exc), exc
    else:
        raise AssertionError("缺响应必须失败")
    print("✅ assert_tool_pairing：缺响应被拒（不合成 repaired 占位）")


def test_batch_boundary_in_compaction():
    """压缩不在工具批次中间切——无孤立 tool 开头（路线 B：trim 通道已删除）。"""
    from deeparche.core.compaction import (
        SCHEMA_STATUS_SOFT_FALLBACK,
        CompactionPolicy,
        Summarizer,
        SummaryResult,
    )
    from deeparche.core.types import Part, Turn

    class _Summary(Summarizer):
        def summarize(self, messages, instructions="", **kwargs):
            return SummaryResult("摘要", SCHEMA_STATUS_SOFT_FALLBACK)

    def tc(cid: str) -> Part:
        return Part(type="tool_call", tool_call_id=cid, tool_name="t",
                    tool_arguments={})

    turns = [
        Turn(role="user", parts=[Part(type="text", text="L1")]),
        Turn(role="assistant", parts=[Part(type="text", text="Z" * 200)]),
        Turn(role="user", parts=[Part(type="text", text="B" * 200)]),
        Turn(role="assistant", parts=[Part(type="text", text="A" * 80), tc("c1")]),
        Turn(role="tool", parts=[Part(type="tool_result", tool_call_id="c1",
                                      tool_name="t", tool_result="r")]),
        Turn(role="user", parts=[Part(type="text", text="u3")]),
    ]

    policy = CompactionPolicy(max_tokens=1000, tail_tokens=10,
                              summarizer=_Summary())
    compacted, why = policy._compact(turns, force=True)   # 2026-10-16：分因返回
    assert compacted is not None, f"应触发压缩（region/foldable 充足）: {why}"
    summary_idx = next(i for i, t in enumerate(compacted)
                       if t.kind == "compaction")
    assert compacted[summary_idx + 1].role != "tool", \
        [t.role for t in compacted]
    print("✅ 组边界吸附：压缩不切工具批次（无孤立 tool 开头）")


if __name__ == "__main__":
    setup_stdout()
    test_sessionlog_merges_parallel_calls()
    test_context_projection_protocol_shape()
    test_media_batch_deferral()
    test_assert_tool_pairing_accepts_valid()
    test_assert_tool_pairing_accepts_out_of_order()
    test_assert_tool_pairing_rejects_interleaved()
    test_assert_tool_pairing_rejects_orphan()
    test_assert_tool_pairing_rejects_missing()
    test_batch_boundary_in_compaction()
    print("消息组装协议测试全部通过 ✅")
