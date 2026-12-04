#!/usr/bin/env python3
"""LLM 三协议通信守卫（2026-09-16——独立协议测试脚本）。

目的（审计处置 P0 前置——"LLM 调整不漂移、不丢功能"证明）：
- **请求面字节守卫**：compatible / responses / claude × 流式/非流式
  六条路径的实际 SDK 请求 kwargs——锁定字段面（存在性/结构/分档），
  供 F1（异常边界）/F3（constants）/F4（默认口径）/R1（构造单源）/
  R2（公共构建抽取）等改动做"零漂移"证明；
- **分派与事件最小面**：chat_stream 分发正确 + text/reasoning/done
  事件形态不变（深覆盖见 test_llm_errors）。
- 本脚本**不触网**：以假 SDK 替换 `adapter._sdk`（既有测试同款模式）。

协议依据：docs/协议规范/（01/02/03 请求面；11_prompt_caching 缓存字段）。

运行：python tests/test_adapter_protocol.py
"""

import os
import sys
from types import SimpleNamespace

code_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, code_dir)
from deeparche.tests._test_bootstrap import setup_stdout  # 导入即钉扎临时根（.tmp/scratch/）


def _make_adapter(protocol: str, *, thinking=None, max_output_tokens=None,
                  sampling=None, prompt_cache=None):
    from deeparche.llm.adapter import ProtocolAdapter, ThinkingConfig
    return ProtocolAdapter(
        protocol=protocol, base_url="https://x.test", api_key="k",
        model="test-model",
        thinking=thinking if thinking is not None else ThinkingConfig(enabled=False),
        max_output_tokens=max_output_tokens, sampling=sampling,
        prompt_cache=prompt_cache, append_suffix=False)


def _capture_sdk(recorder, *, resp=None, chunks=None):
    """假 SDK：三协议 create 面统一记录 kwargs（返回响应/流）。"""
    def _create(**kw):
        recorder.append(kw)
        return iter(chunks) if chunks is not None else resp
    return SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(create=_create)),
        responses=SimpleNamespace(create=_create),
        messages=SimpleNamespace(create=_create),
    )


def _compatible_resp(content="答案"):
    msg = SimpleNamespace(content=content, reasoning_content=None, tool_calls=[])
    return SimpleNamespace(choices=[SimpleNamespace(
        message=msg, finish_reason="stop")], usage=None)


def _responses_resp(content="答案"):
    item = SimpleNamespace(type="message", content=[
        SimpleNamespace(type="output_text", text=content)])
    return SimpleNamespace(output=[item], usage=None, status="completed")


def _claude_resp(content="答案"):
    block = SimpleNamespace(type="text", text=content)
    usage = SimpleNamespace(input_tokens=10, output_tokens=2,
                            cache_read_input_tokens=None,
                            cache_creation_input_tokens=None,
                            output_tokens_details=None)
    return SimpleNamespace(content=[block], usage=usage, stop_reason="end_turn")


def test_request_surface_compatible():
    """compatible 请求面（非流式/流式）：字段分档与 docs/协议规范 01 一致。"""
    from deeparche.llm.adapter import ThinkingConfig

    # ① 非流式：基础字段面
    rec: list = []
    a = _make_adapter("compatible", thinking=ThinkingConfig(enabled=True, effort="medium"))
    a._sdk = lambda: _capture_sdk(rec, resp=_compatible_resp())
    content, calls, usage, reasoning, fr = a.chat(
        [{"role": "user", "content": "hi"}], [{"type": "function"}])
    kw = rec[-1]
    assert kw["model"] == "test-model"
    assert kw["stream"] is False, "非流式 stream=False（显式）"
    assert kw["extra_body"] == {"thinking": {"type": "enabled"}}, kw.get("extra_body")
    assert kw["reasoning_effort"] == "medium", "effort 直传"
    assert kw["tools"] == [{"type": "function"}], "tools 非空才带"
    assert "max_tokens" not in kw, "未配置 max_output_tokens → 不发"
    assert content == "答案" and fr == "stop"

    # ② 非流式：thinking=False 显式 disabled（官方默认开启——必须显式关）
    rec2: list = []
    a2 = _make_adapter("compatible")
    a2._sdk = lambda: _capture_sdk(rec2, resp=_compatible_resp())
    a2.chat([{"role": "user", "content": "hi"}])
    kw2 = rec2[-1]
    assert kw2["extra_body"] == {"thinking": {"type": "disabled"}}, kw2.get("extra_body")
    assert "reasoning_effort" not in kw2
    assert "tools" not in kw2, "空 tools 不带键"

    # ③ 流式：stream_options.include_usage 必带（usage 随 done）
    rec3: list = []
    a3 = _make_adapter("compatible", max_output_tokens=1024)
    a3._sdk = lambda: _capture_sdk(rec3, chunks=[])
    list(a3.chat_stream([{"role": "user", "content": "hi"}]))
    kw3 = rec3[-1]
    assert kw3["stream"] is True
    assert kw3["stream_options"] == {"include_usage": True}, kw3.get("stream_options")
    assert kw3["max_tokens"] == 1024, "配置 max_output_tokens → max_tokens"
    print("✅ compatible 请求面（thinking 显式分档 / effort / tools / max_tokens / include_usage）")


def test_empty_assistant_protocol_shapes():
    """空 assistant：Chat 归一化 + Responses/Claude 严格形状守卫。"""
    call = {"id": "call_1", "type": "function",
            "function": {"name": "do", "arguments": "{}"}}
    a = _make_adapter("compatible")

    def chat(messages):
        return a._kwargs_compatible(
            messages, None, None, None, stream=False)["messages"]

    # Chat：无 tool_calls 的 null/"" -> ""；null/"" + tool_calls -> null
    original = [{"role": "user", "content": "hi"},
                {"role": "assistant", "content": None}]
    out = chat(original)
    assert out[-1]["content"] == "", out[-1]
    assert original[-1]["content"] is None, "归一化不得修改调用方 messages"
    assert chat([{"role": "assistant", "content": ""}])[-1]["content"] == ""
    for content in (None, ""):
        out = chat([{"role": "assistant", "content": content,
                     "tool_calls": [call]}])
        assert out[-1]["content"] is None, out[-1]
        assert out[-1]["tool_calls"] == [call], out[-1]
    out = chat([{"role": "assistant", "content": None,
                 "reasoning_content": "think"}])
    assert out[-1]["content"] == "" and \
        out[-1]["reasoning_content"] == "think", out[-1]

    # 正常 assistant（无 thinking / 有工具正文）的 wire 字节不变
    normal = {"role": "assistant", "content": "答案"}
    assert chat([normal])[-1] == normal
    normal_tool = {"role": "assistant", "content": "说明",
                   "tool_calls": [call]}
    assert chat([normal_tool])[-1] == normal_tool

    # Responses：空 assistant 不得产生 content:null
    items = _make_adapter("responses")._messages_to_responses_input([
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": None},
        {"role": "assistant", "content": ""},
        {"role": "assistant", "content": None, "reasoning_content": "think"},
        {"role": "assistant", "content": "", "tool_calls": [call]},
    ])
    assert not any(m.get("role") == "assistant" and m.get("content") is None
                   for m in items), items

    # Claude：不得出现空 text block / content:null
    _, cmsgs = _make_adapter("claude")._messages_to_claude_format([
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": None},
        {"role": "assistant", "content": ""},
        {"role": "assistant", "content": None, "reasoning_content": "think"},
        {"role": "assistant", "content": "", "tool_calls": [call]},
    ])
    assert not any(m.get("content") is None for m in cmsgs), cmsgs
    for m in cmsgs:
        blocks = m.get("content")
        if isinstance(blocks, list):
            assert not any(b.get("type") == "text" and b.get("text") == ""
                           for b in blocks), m

    # no-thinking 正常：三协议均保留正文，不要求 reasoning
    msgs = [{"role": "user", "content": "hi"},
            {"role": "assistant", "content": "答案"}]
    assert chat(msgs)[-1] == {"role": "assistant", "content": "答案"}
    assert {"role": "assistant", "content": "答案"} in \
        _make_adapter("responses")._messages_to_responses_input(msgs)
    _, cmsgs = _make_adapter("claude")._messages_to_claude_format(msgs)
    assert cmsgs[-1] == {"role": "assistant",
                         "content": [{"type": "text", "text": "答案"}]}, cmsgs
    print("✅ 空 assistant 三协议形状（Chat 归一化 / Responses 无 null / Claude 无空 text）")


def test_request_surface_responses():
    """responses 请求面：input 而非 messages；reasoning/text 分档。"""
    from deeparche.llm.adapter import ThinkingConfig

    rec: list = []
    a = _make_adapter("responses", thinking=ThinkingConfig(enabled=True, effort="low"),
                      max_output_tokens=512)
    a._sdk = lambda: _capture_sdk(rec, resp=_responses_resp())
    content, calls, usage, reasoning, fr = a.chat(
        [{"role": "user", "content": "hi"}],
        [{"type": "function", "function": {"name": "t"}}],
        format={"type": "json_object"})
    kw = rec[-1]
    assert "input" in kw and "messages" not in kw, "responses 用 input"
    assert kw["stream"] is False
    assert kw["reasoning"] == {"effort": "low"}, kw.get("reasoning")
    assert kw["max_output_tokens"] == 512
    assert kw["text"] == {"format": {"type": "json_object"}}, kw.get("text")
    assert isinstance(kw["tools"], list) and kw["tools"], "tools 转换后非空"
    assert content == "答案" and fr == ""

    rec2: list = []
    a2 = _make_adapter("responses")
    a2._sdk = lambda: _capture_sdk(rec2, chunks=[])
    list(a2.chat_stream([{"role": "user", "content": "hi"}]))
    kw2 = rec2[-1]
    assert kw2["stream"] is True and "reasoning" not in kw2
    print("✅ responses 请求面（input / reasoning 分档 / text.format / max_output_tokens）")


def test_request_surface_claude():
    """claude 请求面：max_tokens 必填兜底；system 缓存断点；thinking budget。"""
    from deeparche.llm.adapter import ThinkingConfig

    rec: list = []
    a = _make_adapter("claude", thinking=ThinkingConfig(enabled=True))
    a._sdk = lambda: _capture_sdk(rec, resp=_claude_resp())
    a.chat([{"role": "system", "content": "sys"},
            {"role": "user", "content": "hi"}],
           [{"type": "function", "function": {"name": "t"}}])
    kw = rec[-1]
    assert kw["max_tokens"] == 128000, "max_tokens 必填（缺省兜底 128000）"
    assert kw["stream"] is False
    assert kw["system"] == [{"type": "text", "text": "sys",
                             "cache_control": {"type": "ephemeral"}}], kw.get("system")
    assert kw["thinking"]["type"] == "enabled" and \
        kw["thinking"]["budget_tokens"] > 0, kw.get("thinking")
    assert isinstance(kw["messages"], list) and kw["messages"], "claude messages 转换"
    # claude tools = name + description + input_schema（非 OpenAI function 包装）
    assert isinstance(kw["tools"], list) and kw["tools"][0].get("name") == "t" \
        and "input_schema" in kw["tools"][0], "claude tools 平铺格式"

    # 流式 + 无 system → 不带 system 键
    rec2: list = []
    a2 = _make_adapter("claude")
    a2._sdk = lambda: _capture_sdk(rec2, chunks=[])
    list(a2.chat_stream([{"role": "user", "content": "hi"}]))
    kw2 = rec2[-1]
    assert kw2["stream"] is True and "system" not in kw2
    assert kw2["max_tokens"] == 128000, "流式同样兜底"
    assert "thinking" not in kw2, "thinking=False → 不发 budget"
    print("✅ claude 请求面（max_tokens 兜底 / system cache_control / thinking budget）")


def test_dispatch_and_event_minimal():
    """分派正确 + 事件最小面（text/reasoning/done；usage 键存在）。"""
    from deeparche.llm.adapter import ThinkingConfig

    class FakeChunk:
        def __init__(self, content=None, reasoning=None, finish=None):
            delta = SimpleNamespace(content=content, reasoning_content=reasoning,
                                    tool_calls=[])
            self.choices = [SimpleNamespace(delta=delta, finish_reason=finish)]
            self.usage = None

    rec: list = []
    a = _make_adapter("compatible", thinking=ThinkingConfig(enabled=False))
    a._sdk = lambda: _capture_sdk(rec, chunks=[
        FakeChunk(content="你"), FakeChunk(content="好", reasoning="想"),
        FakeChunk(finish="stop")])
    events = list(a.chat_stream([{"role": "user", "content": "hi"}]))
    types = [e["type"] for e in events]
    assert types.count("text") == 2 and "reasoning" in types, types
    done = [e for e in events if e["type"] == "done"]
    assert done and "usage" in done[0], "done 携带 usage 键"
    assert "error" not in types, "正常流不产 error"

    # 分派：三协议 chat() 返回值形态一致（五元组）
    for proto, resp in (("compatible", _compatible_resp()),
                        ("responses", _responses_resp()),
                        ("claude", _claude_resp())):
        rec2: list = []
        ad = _make_adapter(proto)
        ad._sdk = lambda: _capture_sdk(rec2, resp=resp)
        out = ad.chat([{"role": "user", "content": "hi"}])
        assert isinstance(out, tuple) and len(out) == 5, f"{proto} 应返回五元组"
    print("✅ 分派与事件（text/reasoning/done+usage；三协议五元组形态）")


def test_prompt_cache_ttl_surfaces():
    """TTL 透传：Claude cache_control.ttl / compatible prompt_cache_options。"""
    c = _make_adapter("claude", prompt_cache={"ttl": "1h"})
    kw = c._kwargs_claude([{"role": "system", "content": "S"}, {"role": "user", "content": "hi"}], None,
                          None, None, stream=False)
    assert kw["system"][0]["cache_control"] == {
        "type": "ephemeral", "ttl": "1h"}, kw["system"]
    o = _make_adapter("compatible", prompt_cache={
        "options": {"mode": "explicit", "ttl": "30m"}})
    kwo = o._kwargs_compatible([{"role": "user", "content": "hi"}], None,
                                None, None, stream=False)
    assert kwo["extra_body"]["prompt_cache_options"] == {
        "mode": "explicit", "ttl": "30m"}, kwo
    kwp = o._kwargs_compatible([{"role": "user", "content": "hi"}], None,
                               None, None, stream=False, max_tokens=1)
    assert kwp["max_tokens"] == 1, kwp
    print("✅ TTL 透传（claude 1h / compatible 30m）+ Ping max_tokens=1")


def test_protocol_registry_route_mock():
    """Phase 2：新协议只需注册策略，适配器零 if/elif 直接路由。"""
    from deeparche.llm.adapter import ProtocolAdapter
    from deeparche.llm.protocols import register_protocol

    class MockStrategy:
        name = "mock"
        extra_body_in_kwargs = False
        extensions_to_kwargs = False

        @staticmethod
        def chat(adapter, messages, tools=None, capabilities=None, format=None,
                 *, max_tokens=None):
            return "MOCK-ANSWER", None, None, None, "stop"

        @staticmethod
        def stream(adapter, messages, tools=None, capabilities=None,
                   response_format=None):
            yield {"type": "done", "content": "MOCK-ANSWER"}

        @staticmethod
        def text_block(adapter, text):
            return {"type": "text", "text": text}

        @staticmethod
        def create_client(adapter):
            raise AssertionError("mock 策略不应创建真实客户端")

        @staticmethod
        def bindings():
            return {}

    register_protocol("mock")(MockStrategy)
    a = ProtocolAdapter(protocol="mock", base_url="https://mock.invalid",
                        api_key="k")
    content, *_ = a.chat([{"role": "user", "content": "hi"}])
    assert content == "MOCK-ANSWER", content
    evs = list(a.chat_stream([{"role": "user", "content": "hi"}]))
    assert evs and evs[0]["type"] == "done", evs
    print("✅ 协议策略注册表：mock 协议只注册即路由（适配器零 if/elif）")



def test_claude_thinking_signature_sidecar():
    """v2：signature 只走 RequestView.reasoning 旁路；messages 零污染。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.types import Part, Turn
    from deeparche.llm.adapter import ThinkingConfig

    ctx = ContextManager("SYS")
    ctx.add_assistant(Turn(role="assistant", parts=[
        Part(type="reasoning", text="", thinking_signature="SIG-ABC"),
        Part(type="text", text="hi"),
    ]))
    view = ctx.build_request(mark_sent=False)
    # 通用 messages 不得出现任何签名/供应商私有键
    flat = str(view.messages)
    assert "SIG-ABC" not in flat and "signature" not in flat, view.messages
    assert view.reasoning and view.reasoning[0].assistant_ordinal == 0

    a = _make_adapter("claude", thinking=ThinkingConfig(enabled=True))
    kwargs = a._kwargs_claude(view.messages, None, None, None, stream=False,
                              reasoning=view.reasoning)
    blocks = kwargs["messages"][0]["content"]
    thinking = [b for b in blocks if b.get("type") == "thinking"]
    assert thinking == [{"type": "thinking", "thinking": "",
                         "signature": "SIG-ABC"}], blocks

    # 无签名：不发送 thinking（官方 R3 合法）
    ctx2 = ContextManager("SYS")
    ctx2.add_assistant(Turn(role="assistant", parts=[
        Part(type="reasoning", text="think")]))
    v2 = ctx2.build_request(mark_sent=False)
    kw2 = a._kwargs_claude(v2.messages, None, None, None, stream=False,
                           reasoning=v2.reasoning)
    assert not any(b.get("type") == "thinking"
                   for m in kw2["messages"] if isinstance(m.get("content"), list)
                   for b in m["content"]), kw2["messages"]

    # SSE：thinking_delta → signature_delta → message_stop
    class E:
        def __init__(self, type, **kw):
            self.type = type
            self.__dict__.update(kw)

    usage = SimpleNamespace(input_tokens=1, output_tokens=1,
                            cache_read_input_tokens=0,
                            cache_creation_input_tokens=0,
                            output_tokens_details=None)
    events = [
        E("message_start", message=E("m", usage=usage)),
        E("content_block_delta", delta=E("thinking_delta", thinking="think")),
        E("content_block_delta", delta=E("signature_delta", signature="SIG-SSE")),
        E("message_delta", delta=E("md", stop_reason="end_turn"),
          usage=usage, stop_reason="end_turn"),
        E("message_stop"),
    ]

    class FakeSDK:
        class messages:
            @staticmethod
            def create(**kw):
                return iter(events)

    a2 = _make_adapter("claude", thinking=ThinkingConfig(enabled=True))
    a2._sdk = lambda: FakeSDK()
    out = list(a2.chat_stream([{"role": "user", "content": "hi"}]))
    sigs = [e for e in out if e["type"] == "reasoning_signature"]
    assert sigs and sigs[0]["thinking_signature"] == "SIG-SSE", out
    print("✅ Claude signature 旁路（messages 零污染 / 无签名省略 / SSE 捕获）")

if __name__ == "__main__":
    tests = [
        test_request_surface_compatible,
        test_empty_assistant_protocol_shapes,
        test_request_surface_responses,
        test_request_surface_claude,
        test_dispatch_and_event_minimal,
        test_prompt_cache_ttl_surfaces,
        test_protocol_registry_route_mock,
        test_claude_thinking_signature_sidecar,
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
        print(f"\nLLM 协议守卫: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\nLLM 协议守卫全部通过 ✅（{len(tests)} 项）")
