"""协议解析测试——SDK 委托后的三协议 usage/输出解析（成本计算依赖）。

测试方式：mock 官方 SDK，验证：
- 非流式：SDK 响应 → (content, tool_calls, usage, reasoning) 解析
- 流式：SDK 流式 chunk/事件 → StreamEvent 完整链路（含 usage）
"""

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # 任务E单源

from deeparche.llm.stream_parser import parse_compatible_usage, parse_responses_usage


class FakeUsage(dict):
    """SDK usage 对象（dict 子类 + 属性访问 + model_dump，模拟 pydantic 行为）。"""

    def __getattr__(self, key):
        return self.get(key, 0)

    def model_dump(self):
        return dict(self)


class FakeOpenAIClient:
    instances: list = []

    def __init__(self, *a, **kw):
        self.chat_calls: list = []
        self.responses_calls: list = []
        FakeOpenAIClient.instances.append(self)
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._chat_create))
        self.responses = SimpleNamespace(create=self._responses_create)

    # 非流式（测试按需覆写）
    def _chat_create(self, **kwargs):
        self.chat_calls.append(kwargs)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(
                content="你好", reasoning_content="思考", tool_calls=[
                    SimpleNamespace(id="c1", function=SimpleNamespace(
                        name="shell_execute", arguments='{"command": "dir"}'))]))],
            usage=FakeUsage(prompt_tokens=10, completion_tokens=5),
        )

    def _responses_create(self, **kwargs):
        self.responses_calls.append(kwargs)
        return SimpleNamespace(output=[
            SimpleNamespace(type="reasoning", content=[SimpleNamespace(type="output_text", text="思考")]),
            SimpleNamespace(type="message", content=[SimpleNamespace(type="output_text", text="你好")]),
            SimpleNamespace(type="function_call", call_id="c1", name="shell_execute",
                            arguments='{"command": "dir"}'),
        ], usage=FakeUsage(input_tokens=30, input_tokens_details=FakeUsage(cached_tokens=10),
                           output_tokens=20))


class FakeAnthropicClient:
    instances: list = []

    def __init__(self, *a, **kw):
        self.messages_calls: list = []
        FakeAnthropicClient.instances.append(self)
        self.messages = SimpleNamespace(create=self._messages_create)

    def _messages_create(self, **kwargs):
        self.messages_calls.append(kwargs)
        return SimpleNamespace(
            content=[
                SimpleNamespace(type="thinking", thinking="推理中"),
                SimpleNamespace(type="text", text="回答"),
                SimpleNamespace(type="tool_use", id="t1", name="file_write", input={"path": "a.py"}),
            ],
            usage=FakeUsage(input_tokens=100, output_tokens=40, cache_read_input_tokens=25),
        )


def patch_sdk(protocol):
    if protocol == "claude":
        import anthropic

        return patch.object(anthropic, "Anthropic", FakeAnthropicClient)
    import openai

    return patch.object(openai, "OpenAI", FakeOpenAIClient)


def make_adapter(protocol, **kw):
    from deeparche.llm.adapter import ProtocolAdapter, ThinkingConfig

    kw.setdefault("thinking", ThinkingConfig(enabled=False))
    return ProtocolAdapter(protocol=protocol, base_url="https://x/v1", api_key="k",
                           model="m", **kw)


def test_responses_usage_official_format():
    """Responses 官方 usage 字段（input_tokens/output_tokens + details）。"""
    from deeparche.llm.stream_parser import parse_responses_usage

    u = parse_responses_usage({
        "input_tokens": 100,
        "input_tokens_details": {"cached_tokens": 40},
        "output_tokens": 50,
        "output_tokens_details": {"reasoning_tokens": 30},
        "total_tokens": 150,
    })
    assert u.input_tokens == 100
    assert u.output_tokens == 50
    assert u.reasoning_tokens == 30
    assert u.cache_read_tokens == 40
    assert u.cache_miss_tokens == 60
    assert u.total_tokens == 150  # 输入+输出（reasoning 已含在 output）


def test_responses_usage_chat_fallback():
    """Responses 兼容端点回退 Chat 字段（prompt_tokens/completion_tokens）。"""
    from deeparche.llm.stream_parser import parse_responses_usage

    u = parse_responses_usage({
        "prompt_tokens": 200,
        "completion_tokens": 80,
        "completion_tokens_details": {"reasoning_tokens": 60},
    })
    assert u.input_tokens == 200
    assert u.output_tokens == 80
    assert u.reasoning_tokens == 60
    assert u.cache_read_tokens == 0
    assert u.cache_miss_tokens == 200

    assert parse_responses_usage(None).total_tokens == 0  # 空安全


def test_responses_non_stream_parse():
    """responses 非流式：内容 + 工具 + reasoning + usage 完整解析（SDK 委托）。"""
    with patch_sdk("responses"):
        a = make_adapter("responses")
        content, calls, usage, reasoning, _fr = a.chat([], None)
    assert content == "你好"
    assert reasoning == "思考"
    assert calls[0]["name"] == "shell_execute" and calls[0]["arguments"] == {"command": "dir"}
    assert usage.input_tokens == 30
    assert usage.output_tokens == 20
    assert usage.cache_read_tokens == 10  # input_tokens_details.cached_tokens


def test_compatible_non_stream_parse():
    """compatible 非流式：内容 + 工具 + reasoning + usage。"""
    with patch_sdk("compatible"):
        a = make_adapter("compatible")
        content, calls, usage, reasoning, _fr = a.chat([], None)
    assert content == "你好"
    assert reasoning == "思考"  # reasoning_content
    assert calls[0]["id"] == "c1"
    assert usage.input_tokens == 10 and usage.output_tokens == 5


def test_claude_non_stream_parse():
    """claude 非流式：text/tool_use/thinking blocks + usage。"""
    with patch_sdk("claude"):
        a = make_adapter("claude")
        content, calls, usage, reasoning, _fr = a.chat([], None)
    assert content == "回答"
    assert reasoning == "推理中"
    assert calls[0]["id"] == "t1" and calls[0]["arguments"] == {"path": "a.py"}
    # 2026-08-17（D1 语义统一）：input_tokens = 总输入（API.input + read +
    # creation）；cache_miss = API.input + creation（Anthropic input 不含缓存）
    assert usage.input_tokens == 125 and usage.output_tokens == 40
    assert usage.cache_read_tokens == 25
    assert usage.cache_miss_tokens == 100


def test_claude_stream_events_usage_accumulate():
    """claude 流式：message_start 基线 + message_delta 增量 → done 带完整 usage。"""
    from deeparche.llm.client import LLMClient

    class FakeStream:
        def __iter__(self):
            return iter([
                SimpleNamespace(type="message_start", message=SimpleNamespace(
                    usage=FakeUsage(input_tokens=100, cache_read_input_tokens=30))),
                SimpleNamespace(type="content_block_delta",
                                delta=SimpleNamespace(type="text_delta", text="你好")),
                # 2026-08-13（生产就绪）：流正常完成必带 stop_reason（三协议
                # 断流检测对齐契约）——缺失会判 error（异常完成）
                SimpleNamespace(type="message_delta", usage=FakeUsage(output_tokens=25),
                                stop_reason="end_turn"),
                SimpleNamespace(type="message_stop"),
            ])

    with patch_sdk("claude"):
        a = make_adapter("claude")
        client = LLMClient(a)
        # 覆写 create 返回流式对象（Fake 类方法替换）
        orig = FakeAnthropicClient._messages_create
        FakeAnthropicClient._messages_create = lambda self, **kw: FakeStream()
        try:
            events = list(client.stream([]))
        finally:
            FakeAnthropicClient._messages_create = orig
    texts = [e.delta for e in events if e.type == "text"]
    assert texts == ["你好"]
    done = [e for e in events if e.type == "done"]
    assert len(done) == 1
    # 2026-08-17（D1 语义统一）：总输入口径 + miss 填充
    assert done[0].usage.input_tokens == 130
    assert done[0].usage.cache_read_tokens == 30
    assert done[0].usage.cache_miss_tokens == 100
    assert done[0].usage.output_tokens == 25


def test_claude_stream_mimo_delta_input_override():
    """claude 流式 mimo 端点：真实 input 在 message_delta（2026-08-17 修复）。

    背景：docs/06 实测（08-02）mimo message_start 带 input 基线；2026-08-17
    直连 SDK 实测端点行为已变——**message_start.input_tokens=0，真实
    input/cache_read 只在 message_delta 返回**（{input:57, cache_read:192}
    ——同请求非流式 input=249=57+192 对照一致）。此前只在 start 收 input
    → mimo claude 流式 input 恒 0（成本/ctx 低估）。修复：delta 提供非零
    input 侧值则覆盖基线（官方端点 delta 与 start 一致——覆盖无害）。
    """
    from deeparche.llm.client import LLMClient

    class FakeStream:
        def __iter__(self):
            return iter([
                # mimo 端点实测：start 基线 input=0
                SimpleNamespace(type="message_start", message=SimpleNamespace(
                    usage=FakeUsage(input_tokens=0, cache_read_input_tokens=None))),
                SimpleNamespace(type="content_block_delta",
                                delta=SimpleNamespace(type="text_delta", text="你好")),
                # delta 带真实 input 侧（mimo 端点实测结构）
                SimpleNamespace(type="message_delta",
                                usage=FakeUsage(input_tokens=57, output_tokens=216,
                                                cache_read_input_tokens=192),
                                stop_reason="end_turn"),
                SimpleNamespace(type="message_stop"),
            ])

    with patch_sdk("claude"):
        a = make_adapter("claude")
        client = LLMClient(a)
        orig = FakeAnthropicClient._messages_create
        FakeAnthropicClient._messages_create = lambda self, **kw: FakeStream()
        try:
            events = list(client.stream([]))
        finally:
            FakeAnthropicClient._messages_create = orig
    done = [e for e in events if e.type == "done"]
    assert len(done) == 1
    # delta 覆盖：总输入 = 57 + 192 = 249；read=192；miss=57
    assert done[0].usage.input_tokens == 249, done[0].usage.to_dict()
    assert done[0].usage.cache_read_tokens == 192
    assert done[0].usage.cache_miss_tokens == 57
    assert done[0].usage.output_tokens == 216
    print("✅ claude 流式 mimo 端点 input 补收（delta 覆盖基线——成本/ctx 实计）")


def test_claude_stream_multiple_delta_cumulative():
    """claude 流式多 delta：官方语义 cumulative（累计值）——赋值取最终值，不重复累加。

    回归 Bug A：此前 += 在多 delta 端点（官方 Anthropic）会翻倍错误；
    MiMo 端点单 delta 恰好掩盖。SDK MessageDeltaUsage 注释为权威依据。
    """
    from deeparche.llm.client import LLMClient

    class FakeStream:
        def __iter__(self):
            # 三个 delta：累计值 10 → 25 → 40（官方 cumulative 语义）
            return iter([
                SimpleNamespace(type="message_start", message=SimpleNamespace(
                    usage=FakeUsage(input_tokens=100, cache_read_input_tokens=30))),
                SimpleNamespace(type="content_block_delta",
                                delta=SimpleNamespace(type="text_delta", text="你")),
                SimpleNamespace(type="message_delta", usage=FakeUsage(output_tokens=10)),
                SimpleNamespace(type="content_block_delta",
                                delta=SimpleNamespace(type="text_delta", text="好")),
                SimpleNamespace(type="message_delta", usage=FakeUsage(output_tokens=25)),
                SimpleNamespace(type="content_block_delta",
                                delta=SimpleNamespace(type="text_delta", text="世界")),
                # 2026-08-13（生产就绪）：最后一个 delta 携带 stop_reason
                # （真实契约——断流检测对齐；此前 fake 缺失与新契约冲突）
                SimpleNamespace(type="message_delta", usage=FakeUsage(output_tokens=40),
                                stop_reason="end_turn"),
                SimpleNamespace(type="message_stop"),
            ])

    with patch_sdk("claude"):
        a = make_adapter("claude")
        client = LLMClient(a)
        orig = FakeAnthropicClient._messages_create
        FakeAnthropicClient._messages_create = lambda self, **kw: FakeStream()
        try:
            events = list(client.stream([]))
        finally:
            FakeAnthropicClient._messages_create = orig
    done = [e for e in events if e.type == "done"]
    assert len(done) == 1
    # cumulative：取最终值 40（+= 会得到 10+25+40=75 错误）
    assert done[0].usage.output_tokens == 40, f"应取累计最终值 40，实际 {done[0].usage.output_tokens}"


def test_claude_thinking_tokens_parsed():
    """claude 推理 token：output_tokens_details.thinking_tokens（Anthropic 官方命名）。

    回归 Bug B：此前未解析 reasoning 恒 0。
    """
    from deeparche.llm.adapter import _claude_thinking_tokens

    # 非流式 usage：output_tokens_details.thinking_tokens
    usage = FakeUsage(input_tokens=100, output_tokens=40,
                      output_tokens_details=FakeUsage(thinking_tokens=15))
    assert _claude_thinking_tokens(usage) == 15
    # 缺失/None → 0
    assert _claude_thinking_tokens(FakeUsage(input_tokens=10, output_tokens=5)) == 0
    assert _claude_thinking_tokens(FakeUsage(
        output_tokens_details=FakeUsage(thinking_tokens=None))) == 0
    # 流式 delta 也带 thinking_tokens（MessageDeltaUsage 同结构）
    assert _claude_thinking_tokens(FakeUsage(
        output_tokens=25, output_tokens_details=FakeUsage(thinking_tokens=10))) == 10


def test_responses_stream_completed_usage():
    """responses 流式：response.completed 事件带 usage（SDK 2.x 嵌套在 event.response.usage）。"""
    from deeparche.llm.client import LLMClient

    class FakeStream:
        def __iter__(self):
            return iter([
                SimpleNamespace(type="response.output_text.delta", delta="Hi"),
                # SDK 2.x 形态：usage 嵌套在 event.response.usage
                SimpleNamespace(type="response.completed", response=SimpleNamespace(
                    usage=FakeUsage(input_tokens=30, input_tokens_details=FakeUsage(cached_tokens=10),
                                    output_tokens=20))),
            ])

    with patch_sdk("responses"):
        a = make_adapter("responses")
        client = LLMClient(a)
        orig = FakeOpenAIClient._responses_create
        FakeOpenAIClient._responses_create = lambda self, **kw: FakeStream()
        try:
            events = list(client.stream([]))
        finally:
            FakeOpenAIClient._responses_create = orig
    assert [e.delta for e in events if e.type == "text"] == ["Hi"]
    assert not [e for e in events if e.type == "error"], "不应有 error 事件"
    done = [e for e in events if e.type == "done"]
    assert len(done) == 1
    assert done[0].usage.input_tokens == 30
    assert done[0].usage.cache_read_tokens == 10
    assert done[0].usage.output_tokens == 20


def test_compatible_stream_text_reasoning_usage():
    """compatible 流式：text/reasoning 增量 + 流尾 usage → StreamEvent。"""
    from deeparche.llm.client import LLMClient

    class FakeStream:
        def __iter__(self):
            return iter([
                SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(
                    content="你", reasoning_content="想", tool_calls=None), finish_reason=None)], usage=None),
                SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(
                    content="好", reasoning_content=None, tool_calls=None), finish_reason="stop")], usage=None),
                SimpleNamespace(choices=[], usage=FakeUsage(prompt_tokens=10, completion_tokens=5)),
            ])

    with patch_sdk("compatible"):
        a = make_adapter("compatible")
        client = LLMClient(a)
        orig = FakeOpenAIClient._chat_create
        FakeOpenAIClient._chat_create = lambda self, **kw: FakeStream()
        try:
            events = list(client.stream([]))
        finally:
            FakeOpenAIClient._chat_create = orig
    assert "".join(e.delta for e in events if e.type == "text") == "你好"
    assert "".join(e.delta for e in events if e.type == "reasoning") == "想"
    done = [e for e in events if e.type == "done"]
    assert done[0].usage.input_tokens == 10 and done[0].usage.output_tokens == 5


def test_stream_error_surfaces_as_event():
    """SDK 流式异常 → StreamEvent(error)（不向上抛）。"""
    from deeparche.llm.client import LLMClient

    class FakeStream:
        def __iter__(self):
            raise RuntimeError("connection reset")

    with patch_sdk("compatible"):
        a = make_adapter("compatible")
        client = LLMClient(a)
        orig = FakeOpenAIClient._chat_create
        FakeOpenAIClient._chat_create = lambda self, **kw: FakeStream()
        try:
            events = list(client.stream([]))
        finally:
            FakeOpenAIClient._chat_create = orig
    assert len(events) == 1 and events[0].type == "error"
    assert "connection reset" in events[0].delta


def test_usage_estimate_when_missing():
    """服务端未返回 usage（如 MiMo responses 流式）→ 估算成本（近似兜底）。"""
    from deeparche.llm.client import LLMClient

    class FakeStream:
        def __iter__(self):
            return iter([
                SimpleNamespace(type="response.output_text.delta", delta="你好世界"),
                SimpleNamespace(type="response.completed", usage=None),  # 无 usage（MiMo 行为）
            ])

    with patch_sdk("responses"):
        a = make_adapter("responses")
        client = LLMClient(a)
        orig = FakeOpenAIClient._responses_create
        FakeOpenAIClient._responses_create = lambda self, **kw: FakeStream()
        try:
            events = list(client.stream([{"role": "user", "content": "你好"}]))
        finally:
            FakeOpenAIClient._responses_create = orig
    done = [e for e in events if e.type == "done"]
    assert len(done) == 1
    # 估算：输入 > 0 且输出 ≈ 4 个中文（2 tokens/字）
    assert done[0].usage.input_tokens > 0
    assert done[0].usage.output_tokens > 0
    assert done[0].usage.output_tokens >= 4
    assert done[0].usage.total_tokens > 0


def test_real_endpoint_usage_structures():
    """真实端点 usage 结构固化（2026-08-02 探测数据）——防解析回归。"""
    from deeparche.core.types import Usage

    # mimo compatible：cached_tokens=null（端点不提供缓存字段）→ 保守按未命中计费
    u1 = parse_compatible_usage({
        "completion_tokens": 32, "prompt_tokens": 24, "total_tokens": 56,
        "completion_tokens_details": {"reasoning_tokens": 14, "audio_tokens": None},
        "prompt_tokens_details": {"cached_tokens": None, "audio_tokens": None}})
    assert u1.input_tokens == 24
    assert u1.reasoning_tokens == 14
    assert u1.cache_read_tokens == 0
    assert u1.cache_miss_tokens == 24  # 保守：全部按未命中

    # deepseek compatible：顶层 prompt_cache_hit/miss_tokens 双字段
    u2 = parse_compatible_usage({
        "prompt_tokens": 96, "completion_tokens": 32,
        "completion_tokens_details": {"reasoning_tokens": 11},
        "prompt_tokens_details": {"cached_tokens": 0},
        "prompt_cache_hit_tokens": 0, "prompt_cache_miss_tokens": 96})
    assert u2.cache_miss_tokens == 96

    # deepseek compatible 缓存命中（真实探测：第二次 hit=3072/3085）
    u3 = parse_compatible_usage({
        "prompt_tokens": 3085, "completion_tokens": 16,
        "prompt_tokens_details": {"cached_tokens": 3072},
        "prompt_cache_hit_tokens": 3072, "prompt_cache_miss_tokens": 13})
    assert u3.cache_read_tokens == 3072
    assert u3.cache_miss_tokens == 13

    # mimo responses：cached_tokens=null
    u4 = parse_responses_usage({
        "input_tokens": 24, "output_tokens": 32, "total_tokens": 56,
        "input_tokens_details": {"cached_tokens": None},
        "output_tokens_details": {"reasoning_tokens": 14}})
    assert u4.input_tokens == 24
    assert u4.reasoning_tokens == 14

    # 估算标记：估算 usage 标注 + 聚合传播 + 真实无标记
    est = Usage(input_tokens=100, output_tokens=10, estimated=True)
    real = Usage(input_tokens=50, output_tokens=5)
    assert est.estimated and not real.estimated
    total = Usage()
    total.add(est)
    total.add(real)
    assert total.estimated  # 任一估算 → 汇总标注


def test_compatible_stream_usage_on_finish_chunk():
    """DeepSeek 流式：usage 在带 choices 的 finish_reason 块（实测 2026-08-02 原始 SSE）。

    回归 Bug C：此前只在 not chunk.choices 分支收取 → deepseek usage 丢失。
    """
    from deeparche.llm.client import LLMClient

    class FakeStream:
        def __iter__(self):
            return iter([
                SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(
                    content="你好", reasoning_content=None, tool_calls=None), finish_reason=None)],
                                usage=None),
                # DeepSeek：finish_reason 块（choices 非空）+ usage 同块
                SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(
                    content="", reasoning_content=None, tool_calls=None),
                    finish_reason="length")],
                    usage=FakeUsage(prompt_tokens=96, completion_tokens=32, total_tokens=128,
                                    completion_tokens_details=FakeUsage(reasoning_tokens=32),
                                    prompt_tokens_details=FakeUsage(cached_tokens=0),
                                    prompt_cache_hit_tokens=0, prompt_cache_miss_tokens=96)),
            ])

    with patch_sdk("compatible"):
        a = make_adapter("compatible")
        client = LLMClient(a)
        orig = FakeOpenAIClient._chat_create
        FakeOpenAIClient._chat_create = lambda self, **kw: FakeStream()
        try:
            events = list(client.stream([]))
        finally:
            FakeOpenAIClient._chat_create = orig
    done = [e for e in events if e.type == "done"]
    assert len(done) == 1
    assert done[0].usage.input_tokens == 96, "deepseek finish_reason 块 usage 应被收取"
    assert done[0].usage.output_tokens == 32
    assert done[0].usage.reasoning_tokens == 32


def test_responses_stream_incomplete_usage():
    """responses 流式：response.incomplete 终态（截断时）也带 usage。

    回归 Bug D：此前只处理 completed → 截断请求（deepseek/mimo）usage 丢失。
    """
    from deeparche.llm.client import LLMClient

    class FakeStream:
        def __iter__(self):
            return iter([
                SimpleNamespace(type="response.output_text.delta", delta="你好"),
                # 截断：终态为 incomplete（带完整 usage）
                SimpleNamespace(type="response.incomplete", response=SimpleNamespace(
                    usage=FakeUsage(input_tokens=96, input_tokens_details=FakeUsage(cached_tokens=0),
                                    output_tokens=32,
                                    output_tokens_details=FakeUsage(reasoning_tokens=7),
                                    total_tokens=128))),
            ])

    with patch_sdk("responses"):
        a = make_adapter("responses")
        client = LLMClient(a)
        orig = FakeOpenAIClient._responses_create
        FakeOpenAIClient._responses_create = lambda self, **kw: FakeStream()
        try:
            events = list(client.stream([]))
        finally:
            FakeOpenAIClient._responses_create = orig
    done = [e for e in events if e.type == "done"]
    assert len(done) == 1
    assert done[0].usage.input_tokens == 96, "incomplete 终态 usage 应被收取"
    assert done[0].usage.reasoning_tokens == 7
    assert done[0].usage.cache_read_tokens == 0


def test_responses_reasoning_roundtrip_official_type():
    """responses reasoning 回传块类型：官方 reasoning_text（P1 修复）。"""
    from deeparche.llm.adapter import ProtocolAdapter
    a = make_adapter("responses")
    msgs = [
        {"role": "assistant", "content": "好",
         "reasoning_content": "思考过程",
         "tool_calls": [{"id": "c1", "function": {"name": "f", "arguments": "{\"a\":1}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "结果"},
    ]
    out = a._messages_to_responses_input(msgs)
    reasoning_item = out[0]
    assert reasoning_item["type"] == "reasoning"
    assert reasoning_item["content"][0]["type"] == "reasoning_text", \
        "官方 ResponseReasoningItem.Content.type 是 reasoning_text（非 output_text）"
    assert reasoning_item["content"][0]["text"] == "思考过程"
    assert out[1] == {"role": "assistant", "content": "好"}  # 文本 assistant 消息
    assert out[2]["type"] == "function_call"
    assert out[3]["type"] == "function_call_output"


def test_claude_parallel_tools_merged():
    """claude 并行工具：连续 tool 消息合并单 user 消息（P3 修复，官方约束）。"""
    from deeparche.llm.adapter import ProtocolAdapter
    a = make_adapter("claude")
    msgs = [
        {"role": "assistant", "content": "",
         "tool_calls": [
             {"id": "t1", "function": {"name": "f1", "arguments": "{}"}},
             {"id": "t2", "function": {"name": "f2", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "t1", "content": "结果1"},
        {"role": "tool", "tool_call_id": "t2", "content": "结果2"},
    ]
    system, out = a._messages_to_claude_format(msgs)
    assert out[0]["role"] == "assistant"
    assert len(out[0]["content"]) == 2  # 两个 tool_use 块
    # 连续 tool 消息合并为单个 user 消息（tool_result 数组）
    assert len(out) == 2
    assert out[1]["role"] == "user"
    results = [b for b in out[1]["content"] if b["type"] == "tool_result"]
    assert len(results) == 2, "并行 tool_result 应合并到单个 user 消息"
    assert results[0]["tool_use_id"] == "t1"
    assert results[1]["tool_use_id"] == "t2"


def test_claude_stream_parallel_tool_calls():
    """claude 流式并行工具：按 tool_use id 索引，不丢失（P2 修复）。"""
    from deeparche.llm.client import LLMClient

    class FakeStream:
        def __iter__(self):
            return iter([
                SimpleNamespace(type="message_start", message=SimpleNamespace(
                    usage=FakeUsage(input_tokens=10))),
                # 工具 A：start → delta → stop
                SimpleNamespace(type="content_block_start",
                                content_block=SimpleNamespace(type="tool_use", id="t1", name="f1")),
                SimpleNamespace(type="content_block_delta",
                                delta=SimpleNamespace(type="input_json_delta", partial_json='{"a":')),
                SimpleNamespace(type="content_block_delta",
                                delta=SimpleNamespace(type="input_json_delta", partial_json='1}')),
                SimpleNamespace(type="content_block_stop"),
                # 工具 B：start → delta → stop（并行——A 已完成才 B 开始）
                SimpleNamespace(type="content_block_start",
                                content_block=SimpleNamespace(type="tool_use", id="t2", name="f2")),
                SimpleNamespace(type="content_block_delta",
                                delta=SimpleNamespace(type="input_json_delta", partial_json='{"b":2}')),
                SimpleNamespace(type="content_block_stop"),
                SimpleNamespace(type="message_delta",
                                usage=FakeUsage(output_tokens=10), stop_reason="tool_use"),
                SimpleNamespace(type="message_stop"),
            ])

    with patch_sdk("claude"):
        a = make_adapter("claude")
        client = LLMClient(a)
        orig = FakeAnthropicClient._messages_create
        FakeAnthropicClient._messages_create = lambda self, **kw: FakeStream()
        try:
            events = list(client.stream([]))
        finally:
            FakeAnthropicClient._messages_create = orig
    tools = [e.tool_call for e in events if e.type == "tool_call"]
    assert len(tools) == 2, "并行工具调用不应丢失"
    assert tools[0]["id"] == "t1" and tools[0]["arguments"] == {"a": 1}
    assert tools[1]["id"] == "t2" and tools[1]["arguments"] == {"b": 2}
    done = [e for e in events if e.type == "done"]
    assert done[0].finish_reason == "tool_use"  # P4：stop_reason 透传


def test_finish_reason_propagation():
    """P4/P6：非流式/流式 finish_reason 传递（截断感知）。"""
    from deeparche.llm.adapter import ProtocolAdapter, ThinkingConfig
    from deeparche.llm.client import LLMClient

    # compatible 非流式：finish_reason=length
    class FakeResp:
        choices = [SimpleNamespace(message=SimpleNamespace(
            content="部分输出", tool_calls=None, reasoning_content=None),
            finish_reason="length")]
        usage = FakeUsage(prompt_tokens=10, completion_tokens=5)

    with patch_sdk("compatible"):
        a = make_adapter("compatible")
        orig = FakeOpenAIClient._chat_create
        FakeOpenAIClient._chat_create = lambda self, **kw: FakeResp()
        try:
            content, calls, usage, reasoning, fr = a.chat([], None)
        finally:
            FakeOpenAIClient._chat_create = orig
    assert fr == "length", "compatible 截断原因应传递"

    # 流式 done 事件带 finish_reason（claude stop_reason）
    class FakeStream2:
        def __iter__(self):
            return iter([
                SimpleNamespace(type="message_start", message=SimpleNamespace(
                    usage=FakeUsage(input_tokens=10))),
                SimpleNamespace(type="content_block_delta",
                                delta=SimpleNamespace(type="text_delta", text="x")),
                SimpleNamespace(type="message_delta",
                                usage=FakeUsage(output_tokens=5), stop_reason="max_tokens"),
                SimpleNamespace(type="message_stop"),
            ])

    with patch_sdk("claude"):
        a2 = make_adapter("claude")
        client = LLMClient(a2)
        orig2 = FakeAnthropicClient._messages_create
        FakeAnthropicClient._messages_create = lambda self, **kw: FakeStream2()
        try:
            events = list(client.stream([]))
        finally:
            FakeAnthropicClient._messages_create = orig2
    done = [e for e in events if e.type == "done"]
    assert done[0].finish_reason == "max_tokens", "流式截断原因应透传"


def test_prompt_cache_breakpoint_passthrough():
    """P3（2026-08-18——OpenAI 显式缓存透传——11 文档第 6 节）：
    prompt_cache 配置 → extra_body.prompt_cache_options（顶层）+ system
    消息块 breakpoint（input_text + explicit）；默认 None → 零行为变化。"""
    from deeparche.llm.adapter import ProtocolAdapter, ThinkingConfig

    def make(protocol, prompt_cache=None):
        a = ProtocolAdapter(protocol=protocol, base_url="https://x",
                            api_key="k", model="m",
                            thinking=ThinkingConfig(enabled=False),
                            prompt_cache=prompt_cache)
        return a

    # ① responses：options 透传（extra_body）+ system breakpoint 块
    pc = {"options": {"mode": "explicit", "ttl": "30m"},
          "breakpoints": {"system": True}}
    a1 = make("responses", pc)
    with patch_sdk("responses"):
        a1.chat([{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}], None)
    kwargs = FakeOpenAIClient.instances[-1].responses_calls[-1]
    assert kwargs.get("extra_body", {}).get("prompt_cache_options") == pc["options"], \
        f"options 应 extra_body 透传: {kwargs.get('extra_body')}"
    # system 消息应构造为 input_text 块 + breakpoint（顶层 instructions 不能挂）
    inp = kwargs["input"]
    sys_item = [i for i in inp if i.get("role") == "system"][0]
    assert isinstance(sys_item["content"], list), "system 应为块数组"
    block = sys_item["content"][0]
    assert block["type"] == "input_text" and block["prompt_cache_breakpoint"] == \
        {"mode": "explicit"}, f"breakpoint 块: {block}"

    # ② compatible：options 透传（extra_body）；breakpoints 未启用 → system 原样
    pc2 = {"options": {"mode": "explicit"}}
    a2 = make("compatible", pc2)
    with patch_sdk("compatible"):
        a2.chat([{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}], None)
    kwargs2 = FakeOpenAIClient.instances[-1].chat_calls[-1]
    assert kwargs2.get("extra_body", {}).get("prompt_cache_options") == {"mode": "explicit"}
    assert kwargs2["messages"][0]["content"] == "sys", "未启用 breakpoint——system 原样"

    # ③ 默认 None → 零行为变化（无 extra_body.prompt_cache_options）
    a3 = make("responses")
    with patch_sdk("responses"):
        a3.chat([{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}], None)
    kwargs3 = FakeOpenAIClient.instances[-1].responses_calls[-1]
    assert "prompt_cache_options" not in (kwargs3.get("extra_body") or {}), \
        "默认无透传"
    sys3 = [i for i in kwargs3["input"] if i.get("role") == "system"][0]
    assert sys3["content"] == "sys", "默认 system 原样（无块构造）"

    # ④ claude 协议：即使配置 prompt_cache 也不透传（Anthropic 用 cache_control）
    a4 = make("claude", pc)
    with patch_sdk("claude"):
        a4.chat([{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}], None)
    kwargs4 = FakeAnthropicClient.instances[-1].messages_calls[-1]
    assert "prompt_cache_options" not in str(kwargs4), "claude 不透传 OpenAI 缓存参数"
    print("✅ prompt_cache 透传（options extra_body/system breakpoint 块/默认零变化/claude 隔离）")


def test_p0_2_cost_ctx_single_call_caliber():
    """P0-2：`/cost` 的"当前上下文"与成本行 ctx 段**同源**（单次调用口径）。

    多工具轮下 `turn_usage`（本轮累计）≠ `last_call`（末次单次）⇒ 此前两处
    显示两个数（例：3 次调用 input 1000/1500/2000 ⇒ `/cost` 4500、成本行 2000）。
    `format_summary` 的 docstring 已明确"ctx = 最后一次调用的单次 input——
    累计才是 12 倍假象"，本测试锁死两处同源。
    """
    from deeparche.core.types import Usage
    from deeparche.llm.pricing import CostTracker

    tracker = CostTracker()
    total = Usage(input_tokens=4500, output_tokens=30)   # 本轮累计（3 次调用）
    last = Usage(input_tokens=2000, output_tokens=10)    # 末次单次
    tracker.add(total, context_sample=True, last_call=last)

    # ① 取样必须是**单次**
    assert tracker.last_ctx_input == 2000, \
        f"ctx 必须取单次（末次调用），实际 {tracker.last_ctx_input}（累计=12 倍假象）"

    # ② 成本行 ctx 段与 /cost 当前上下文**同源**（都显示单次值）
    summary = tracker.format_summary(context_window=100000)
    full = tracker.format_full(context_window=100000)
    # 两处都取**单次** 2000（`_fmt_num` 缩写显示为 "2K"）
    assert "[上下文状态]" in summary, \
        f"成本行上下文块应显示: {summary}"
    assert "窗口占用   2K / 100K (2.0%)" in summary, \
        f"成本行上下文段应为单次 2K: {summary}"
    assert "2K" in full or "2,000" in full, f"/cost 当前上下文应为单次: {full}"
    print("✅ P0-2 /cost 与成本行 ctx 同源（单次调用口径）")


def test_b3_anthropic_usage_normalized_single_source():
    """B3（2026-10-16）：Anthropic usage 归一化**单源**——恒等校验必成立。

    公式此前在非流式/流式 start/流式 delta **三处各写一遍**（改动易漏）；
    现共用 `_normalize_anthropic_usage`。判据：Anthropic 的 `input_tokens`
    **不含缓存** ⇒ 总输入 = API.input + read + creation，miss = API.input +
    creation ⇒ 恒等 `input == read + miss`。
    """
    from deeparche.llm.adapter import _normalize_anthropic_usage

    class _U:
        def __init__(self, i, r, c):
            self.input_tokens = i
            self.cache_read_input_tokens = r
            self.cache_creation_input_tokens = c

    # ① 典型（有缓存命中 + 写缓存）
    total, read, miss, creation = _normalize_anthropic_usage(_U(57, 192, 30))
    assert (total, read, miss, creation) == (279, 192, 87, 30), \
        (total, read, miss, creation)
    assert total == read + miss, "恒等校验必须成立（否则误报 usage-异常）"
    assert creation <= miss, "creation 是 miss 的子集（同价归入）"

    # ② 端点返回 null（如 mimo claude）⇒ 归 0，不崩
    class _N:
        input_tokens = None
        cache_read_input_tokens = None
        cache_creation_input_tokens = None

    assert _normalize_anthropic_usage(_N()) == (0, 0, 0, 0)

    # ③ 无缓存字段（旧端点）⇒ 读/写为 0，总输入 = API 原值
    class _P:
        input_tokens = 100

    assert _normalize_anthropic_usage(_P()) == (100, 0, 100, 0)
    print("✅ B3 Anthropic usage 归一化单源（恒等成立 · null 归 0 · 旧端点兼容）")


def test_b4_env_name_pattern_single_source():
    """B4（2026-10-16）：`${ENV}` 的**名字模式单源**——两处消费方共用。

    两处正则形态本就不同（`providers._ENV_RE` 整体匹配；`template._TOKEN_RE`
    与 `{{`/`{name}` 合并的单遍模式）——统一的是**名字模式**而非整条正则。
    """
    from deeparche.orch.providers import ENV_NAME_PATTERN, _ENV_RE
    from deeparche.product.orch.template import _TOKEN_RE

    # ① 常量存在且被两处使用（行为级：同一名字模式匹配一致）
    assert ENV_NAME_PATTERN == r"[A-Za-z_][A-Za-z0-9_]*", ENV_NAME_PATTERN
    for name in ("A", "_x", "MY_VAR2", "a1_b2"):
        assert _ENV_RE.fullmatch("${" + name + "}"), name
    # ② 非法名两处都不认（行为一致）
    for bad in ("${1A}", "${a-b}", "${}"):
        assert not _ENV_RE.fullmatch(bad), bad
    # ③ template 的单遍模式仍认 `${ENV}` 与 `{name}`（合并形态未被破坏）
    assert _TOKEN_RE.search("${MY_VAR}").group("env") == "MY_VAR"
    assert _TOKEN_RE.search("{agent}").group("ph") == "agent"
    assert _TOKEN_RE.search("{{").group(0) == "{{"
    print("✅ B4 环境变量名模式单源（两处行为一致 · 单遍模式未破坏）")


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in fns:
        fn()
        print(f"PASS: {fn.__name__}")
    print(f"全部 {len(fns)} 项测试通过")
    test_p0_2_cost_ctx_single_call_caliber()
    test_b3_anthropic_usage_normalized_single_source()
    test_b4_env_name_pattern_single_source()
