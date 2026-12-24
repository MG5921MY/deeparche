#!/usr/bin/env python3
"""PLAN-000478 C3：compaction checkpoint 表驱动守卫与脱敏样本回放。

覆盖（DEC-000150 / REQ-000005）：

1. 表驱动分类：exact / canonicalized -> exact；缺段/额外段/顺序/
   heading 层级偏差/preamble/空段 -> soft_fallback；空/纯空白/toolCall/
   非 stop-length/超输出/非字符串 -> hard reject。
2. 静态脱敏样本回放：fixture 只含模型输出文本与终止/用法元数据，
   测试不调用 API，也不写用户会话。
3. soft 接受并保留原文（不自动补段、不伪装 exact）；hard reject 时
   上下文与事件不变；schema_status 在结果/事件/下一上下文可见。
4. 摘要请求只发生一次（无额外语义请求）；产品通道 C 仍是 isolated
   tools=[] 请求，不携带主会话前缀。

原有 exact/soft/hard 测试作为冻结基线，本文件只新增守卫，不修改或
削弱既有断言。
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import warnings
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._config_fixture import write_config  # noqa: E402
from deeparche.tests._test_bootstrap import (  # noqa: E402,F401
    scoped_user_config,
    scratch_path,
    setup_stdout,
)

from deeparche.core.compaction import (  # noqa: E402
    COMPACTION_KIND,
    CompactionPolicy,
    LLMSummarizer,
    SCHEMA_STATUS_EXACT,
    SCHEMA_STATUS_SOFT_FALLBACK,
    validate_summary_output,
)
from deeparche.core.context import KIND_COMPACTION, ContextManager  # noqa: E402
from deeparche.core.types import Part, StreamEvent, Turn, Usage  # noqa: E402
from deeparche.product.orch.model_calls.service import (  # noqa: E402
    SystemModelCallService,
)
from deeparche.product.orch.model_calls.summarizer import (  # noqa: E402
    SystemModelSummarizer,
)

_FIXTURE = (Path(__file__).with_name("fixtures")
            / "compaction_checkpoint" / "samples.json")

_SUMMARIZE_CONFIG = """\
[agent]
provider = "fake"
model = "fake-model"

[providers.fake]
base_url = "https://fake.invalid/v1"
api_key = "${MC_FAKE_KEY}"
protocol = "compatible"
default_model = "fake-model"

[model_calls.summarize]
enabled = true
provider = "fake"
"""


# ============================================================
# 静态样本与回放桩（不调用 API）
# ============================================================

def _load_samples() -> list[dict]:
    with _FIXTURE.open(encoding="utf-8") as handle:
        payload = json.load(handle)
    assert payload["schema"] == \
        "deeparche.compaction_checkpoint_samples.v1", payload.get("schema")
    return list(payload["samples"])


def _sample(name: str) -> dict:
    return next(case for case in _load_samples() if case["name"] == name)


def _case_kwargs(case: dict) -> dict:
    kwargs: dict = {"finish_reason": str(case.get("finish_reason", "stop"))}
    if case.get("tool_calls"):
        kwargs["tool_calls"] = [{"id": "c1", "name": "read",
                                 "arguments": {"path": "src/a.py"}}]
    for key in ("output_tokens", "max_output_tokens"):
        if key in case:
            kwargs[key] = case[key]
    return kwargs


class _ReplayAdapter:
    """LLMSummarizer 只读取 model / max_output_tokens（输出预算）。"""

    def __init__(self, max_output_tokens: int | None = None) -> None:
        self.model = "replay-fake"
        self.max_output_tokens = max_output_tokens


class _ReplayLLM:
    """静态回放 LLM：只发 fixture 文本/终止/usage，不连任何端点。"""

    def __init__(self, text, *, finish: str = "stop",
                 tool_call: dict | None = None, usage: Usage | None = None,
                 max_output_tokens: int | None = None) -> None:
        self._text = text
        self._finish = finish
        self._tool_call = tool_call
        self._usage = usage
        self.adapter = _ReplayAdapter(max_output_tokens)
        self.calls = 0
        self.messages: list[list[dict]] = []
        self.tool_args: list = []

    def stream(self, messages, tools=None, capabilities=None, **kwargs):
        self.calls += 1
        self.messages.append(list(messages))
        self.tool_args.append(tools)
        if self._text:
            yield StreamEvent(type="text", delta=self._text)
        if self._tool_call:
            yield StreamEvent(type="tool_call", tool_call=self._tool_call)
        yield StreamEvent(type="done", finish_reason=self._finish,
                          usage=self._usage)


def _replay_case(case: dict) -> tuple[_ReplayLLM, object, list]:
    usage = (Usage(output_tokens=case["output_tokens"])
             if "output_tokens" in case else None)
    tool_call = ({"id": "c1", "name": "read", "arguments": {}}
                 if case.get("tool_calls") else None)
    llm = _ReplayLLM(
        case.get("text"),
        finish=str(case.get("finish_reason", "stop")),
        tool_call=tool_call,
        usage=usage,
        max_output_tokens=case.get("max_output_tokens"),
    )
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        result = LLMSummarizer(
            llm, no_response_timeout_s=180).summarize(
                [{"role": "user", "content": "静态脱敏回放（不调用 API）"}])
    return llm, result, caught


def _turn(role: str, text: str) -> Turn:
    return Turn(role=role, parts=[Part(type="text", text=text)])


def _long_turns() -> list[Turn]:
    turns: list[Turn] = []
    for i in range(30):
        turns.append(_turn("user", f"用户问题 {i}（这是一段较长的历史问题）" * 3))
        turns.append(_turn("assistant", f"助手回答 {i}" + "内容" * 80))
    return turns


def _rounds() -> ContextManager:
    ctx = ContextManager("SYS")
    for i in range(6):
        ctx.add_user(f"用户问题 {i}（压缩守卫历史）" * 3)
        ctx.add_assistant(Turn(role="assistant", parts=[
            Part(type="text", text="回答" * 120)]))
    return ctx


# ============================================================
# 1. 表驱动分类（静态 fixture）
# ============================================================

def test_checkpoint_matrix_static_samples():
    """exact/canonical/soft/hard 的 expected 表；所有样本来自静态 fixture。"""
    samples = _load_samples()
    assert len(samples) >= 10, len(samples)
    seen: set[str] = set()
    for case in samples:
        name = case["name"]
        assert name not in seen, f"样本名重复: {name}"
        seen.add(name)
        check = validate_summary_output(case.get("text"),
                                        **_case_kwargs(case))
        expected = case["expected"]
        if expected == "reject":
            assert check.text is None, name
            assert check.schema_status is None, name
            assert check.hard_error == case["hard_error"], (name,
                                                            check.hard_error)
            continue
        assert check.text is not None, name
        assert check.schema_status == expected, (name, check.schema_status)
        assert check.text == case["expected_text"], name
        assert list(check.missing_sections) == case["missing_sections"], name
        assert list(check.extra_sections) == case["extra_sections"], name
        assert list(check.empty_sections) == case["empty_sections"], name
        assert check.canonicalized is case["canonicalized"], name
        assert check.preamble is case["preamble"], name
        if expected == SCHEMA_STATUS_SOFT_FALLBACK:
            # soft 保留原文：不自动补段/不把归一后的文本写回。
            assert check.text == str(case["text"]).strip(), name
    print(f"✅ checkpoint 表驱动分类（{len(samples)} 个静态样本）")


# ============================================================
# 2. 静态脱敏样本回放（不调用 API）
# ============================================================

def test_checkpoint_samples_replay_without_api():
    """回放 fixture：每次摘要只发一次请求，请求形状仍是 isolated。"""
    replayed = 0
    for case in _load_samples():
        if case["name"] == "hard_non_string_sanitized":
            # 非字符串正文无法从流事件表达；分类矩阵已覆盖。
            continue
        llm, result, caught = _replay_case(case)
        name = case["name"]
        expected = case["expected"]
        assert llm.calls == 1, f"{name}: 只允许一次摘要请求"
        assert llm.tool_args == [None], f"{name}: 摘要器不得传工具面"
        assert len(llm.messages) == 1, name
        sent = llm.messages[0]
        assert len(sent) == 2, name
        assert sent[0]["role"] == "system" and sent[0]["content"], name
        assert sent[1]["role"] == "user", name
        if expected == "reject":
            assert result is None, name
            assert any("checkpoint" in str(w.message) for w in caught), \
                (name, [str(w.message) for w in caught])
        else:
            assert result is not None, name
            assert result.schema_status == expected, (name,
                                                      result.schema_status)
            assert result.text == case["expected_text"], name
        replayed += 1
    assert replayed >= 12, replayed
    print(f"✅ 静态脱敏样本回放（{replayed} 个；无 API、单次请求、无工具面）")


# ============================================================
# 3. 结果 / 事件 / 下一上下文 / hard 不变
# ============================================================

def _assert_accepted_and_projected(case: dict, *, auto: bool) -> None:
    expected = case["expected"]
    assert expected in (SCHEMA_STATUS_EXACT, SCHEMA_STATUS_SOFT_FALLBACK)
    ctx = _rounds()
    llm = _ReplayLLM(case["text"])
    policy = CompactionPolicy(
        max_tokens=4096, tail_tokens=800, pinned_user_policy="none",
        summarizer=LLMSummarizer(llm, no_response_timeout_s=180))
    if auto:
        policy.api_input = 4000
        result = policy.maybe_compact(ctx.turns)
        why = ""
    else:
        result, why = policy.compact_now(ctx.turns)
    assert result is not None, (case["name"], why)
    assert llm.calls == 1, f"{case['name']}: 不得额外语义请求"
    assert policy.last_compaction.get("schema_status") == expected
    assert policy.last_summary == case["expected_text"]
    marker = next(t for t in result if t.kind == COMPACTION_KIND)
    assert marker.schema_status == expected, case["name"]
    assert marker.text == case["expected_text"], case["name"]
    if expected == SCHEMA_STATUS_SOFT_FALLBACK:
        assert marker.text == str(case["text"]).strip(), case["name"]
        for missing in case["missing_sections"]:
            assert missing not in marker.text, \
                f"{case['name']}: soft 不得自动补段 {missing}"

    event_id = ctx.apply_compaction(policy.last_compaction)
    event = next(e for e in ctx.events if e.event_id == event_id)
    assert event.kind == KIND_COMPACTION, case["name"]
    assert event.payload["schema_status"] == expected, case["name"]
    assert event.payload["summary"] == case["expected_text"], case["name"]
    projected = next(t for t in ctx.turns if t.kind == COMPACTION_KIND)
    assert projected.schema_status == expected, case["name"]
    assert projected.text == case["expected_text"], case["name"]


def test_checkpoint_result_event_context_matrix():
    """exact/soft 状态在结果/事件/下一上下文可见；hard 上下文/事件不变。"""
    exact = _sample("exact_sanitized")
    soft = _sample("soft_missing_extra_sanitized")
    hard = _sample("hard_finish_tool_calls_sanitized")

    _assert_accepted_and_projected(exact, auto=True)
    _assert_accepted_and_projected(soft, auto=False)

    ctx = _rounds()
    before_events = [e.to_dict() for e in ctx.events]
    before_turns = [(t.event_id, t.text, t.kind) for t in ctx.turns]
    llm = _ReplayLLM(hard["text"], finish=hard["finish_reason"])
    policy = CompactionPolicy(
        max_tokens=4096, tail_tokens=800, pinned_user_policy="none",
        summarizer=LLMSummarizer(llm, no_response_timeout_s=180))
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        result, why = policy.compact_now(ctx.turns)
    assert result is None and why == "summary_failed", (result, why)
    assert llm.calls == 1, "hard invalid 只允许一次请求（不重试）"
    assert policy.last_summary is None and policy.last_compaction == {}
    assert any("checkpoint" in str(w.message) for w in caught), \
        [str(w.message) for w in caught]
    assert [e.to_dict() for e in ctx.events] == before_events
    assert [(t.event_id, t.text, t.kind) for t in ctx.turns] == before_turns
    assert not any(e.kind == KIND_COMPACTION for e in ctx.events)
    print("✅ schema_status 结果/事件/下一上下文可见；soft 原文保留；"
          "hard 上下文/事件不变")


# ============================================================
# 4. 产品通道 C：isolated / tools=[] 请求形状不变
# ============================================================

class _ProductSink:
    def __init__(self) -> None:
        self.messages: list[list[dict]] = []
        self.tools: list = []
        self.kwargs: list[dict] = []


class _ProductFakeAdapter:
    model = "fake-model"
    base_url = "https://fake.invalid/v1"
    api_key = "k"
    thinking = None
    timeout = 120.0
    max_retries = 3
    append_suffix = True
    headers: dict = {}
    prompt_cache = None
    _client = None
    max_output_tokens = None

    def __init__(self, text: str, sink: _ProductSink) -> None:
        self._text = text
        self._sink = sink

    def chat(self, messages, tools=None, capabilities=None, format=None):
        self._sink.messages.append(messages)
        self._sink.tools.append(tools)
        return self._text, None, None, None, "stop"

    def chat_stream(self, messages, tools=None, capabilities=None, format=None,
                    **kwargs):
        self._sink.messages.append(messages)
        self._sink.tools.append(tools)
        self._sink.kwargs.append(dict(kwargs))
        yield {"type": "text", "delta": self._text}
        yield {"type": "done", "usage": None, "finish_reason": "stop"}


@contextlib.contextmanager
def _product_fake_adapter(text: str):
    import deeparche.orch.providers as providers_mod
    real = providers_mod.build_adapter
    sink = _ProductSink()
    providers_mod.build_adapter = lambda **kwargs: _ProductFakeAdapter(
        text, sink)
    saved_key = os.environ.get("MC_FAKE_KEY")
    os.environ["MC_FAKE_KEY"] = "k"
    try:
        yield sink
    finally:
        providers_mod.build_adapter = real
        if saved_key is None:
            os.environ.pop("MC_FAKE_KEY", None)
        else:
            os.environ["MC_FAKE_KEY"] = saved_key


def test_checkpoint_product_request_shape_isolated():
    """产品摘要：system + user 两条、无主会话前缀、tools=[]、单次调用。"""
    from deeparche.core.compaction import SUMMARY_SYSTEM_PROMPT

    exact = _sample("exact_sanitized")
    work = Path(scratch_path("c3_guard_work_"))
    write_config(work, "deeparche.toml", _SUMMARIZE_CONFIG, encoding="utf-8")
    prefix = {
        "messages": [
            {"role": "system", "content": "SYS-PREFIX-不应进入摘要"},
            {"role": "user", "content": "主会话前缀-不应进入摘要"},
        ],
        "tools": [{"type": "function",
                   "function": {"name": "x",
                                "parameters": {"type": "object",
                                               "properties": {}}}}],
    }
    with scoped_user_config(prefix="c3_guard_home_"), \
            _product_fake_adapter(exact["text"]) as sink, \
            warnings.catch_warnings(record=True):
        warnings.simplefilter("always")
        service = SystemModelCallService(str(work))
        summarizer = SystemModelSummarizer(str(work), service=service)
        policy = CompactionPolicy(
            max_tokens=4096, tail_tokens=800, pinned_user_policy="recent",
            summarizer=summarizer, prefix_provider=lambda: prefix)
        policy.api_input = 4000
        result = policy.maybe_compact(_long_turns())
        assert result is not None
        assert policy.last_compaction["schema_status"] == SCHEMA_STATUS_EXACT
        assert len(sink.messages) == 1, "摘要只允许一次请求"
        sent = sink.messages[0]
        assert len(sent) == 2, sent
        assert sent[0]["role"] == "system", sent
        assert sent[1]["role"] == "user", sent
        assert SUMMARY_SYSTEM_PROMPT.strip() in sent[0]["content"], sent[0]
        content = str(sent[1]["content"])
        assert "SYS-PREFIX-不应进入摘要" not in content
        assert "主会话前缀-不应进入摘要" not in content
        assert "[Assistant]" in content, "请求应包含折叠轮次内容"
        assert sink.tools == [[]], f"摘要请求必须 tools=[]: {sink.tools!r}"
        assert policy.last_compaction["injected"] is False
        assert service.cost_lines()["summarize"]["calls"] == 1
    print("✅ 产品摘要 isolated 请求形状（system + user、tools=[]、无主会话前缀）")


if __name__ == "__main__":
    tests = [
        test_checkpoint_matrix_static_samples,
        test_checkpoint_samples_replay_without_api,
        test_checkpoint_result_event_context_matrix,
        test_checkpoint_product_request_shape_isolated,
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
        print(f"\ncheckpoint guard 测试: {len(tests) - failed}/{len(tests)} "
              f"通过，{failed} 失败")
        sys.exit(1)
    print(f"\ncheckpoint guard 测试全部通过 ✅（{len(tests)} 项）")
