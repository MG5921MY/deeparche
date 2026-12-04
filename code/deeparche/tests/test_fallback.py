#!/usr/bin/env python3
"""FallbackLLM 故障转移测试（F1 2026-09-16——建立期判定修复）。

背景（审计 P0.3 核实）：LLMClient.stream 把建立/传输异常**转为 error
事件**（不抛）；FallbackLLM 此前"首项成功即绑定"→ 把 error 事件当成功
→ **真实失败路径上永不切换**。修复：首项即 error 事件 = 建立期失败 →
继续下一个 provider；全失败交付末位 error 事件（保留 loop 错误语义）。

覆盖：
- 首项 error 事件 → 切换到下一个（核心修复）
- provider.stream 直抛 → 切换（原行为保持）
- 空流 → 切换（原行为保持）
- 首项正常、流中途 error → **不切换**、原样交付（原语义保持）
- 全 provider 建立失败 → 交付末位 error 事件（不抛、active=None）
- complete() 路径：异常切换 + 全失败抛最后异常（原语义保持）

运行：python tests/test_fallback.py
"""

import os
import sys
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402


def _err(delta="Stream error: Connection error."):
    return {"type": "error", "delta": delta, "extra": {}}


def _text(delta="回答"):
    return {"type": "text", "delta": delta}


def _done():
    return {"type": "done", "usage": None}


class _FakeClient:
    """可编程假客户端（stream 事件序列 / 直抛 / complete 结果）。"""

    def __init__(self, events=None, raise_on_stream=None, complete_result=None,
                 complete_exc=None):
        self.events = events or []
        self.raise_on_stream = raise_on_stream
        self.complete_result = complete_result
        self.complete_exc = complete_exc
        self.stream_calls = 0

    def stream(self, messages, tools=None, capabilities=None):
        self.stream_calls += 1
        if self.raise_on_stream is not None:
            raise self.raise_on_stream
        yield from self.events

    def complete(self, messages, tools=None, capabilities=None):
        if self.complete_exc is not None:
            raise self.complete_exc
        return self.complete_result


def test_first_error_event_switches():
    """核心修复：首项即 error 事件（建立期失败）→ 切换下一个 provider。"""
    from deeparche.llm.fallback import FallbackLLM

    a = _FakeClient(events=[_err("Stream error: auth failed")])
    b = _FakeClient(events=[_text("B 回答"), _done()])
    llm = FallbackLLM([a, b])
    events = list(llm.stream([{"role": "user", "content": "hi"}]))
    assert [e["type"] for e in events] == ["text", "done"], events
    assert events[0]["delta"] == "B 回答", "应交付 B 的内容"
    assert llm.active_provider is b, "active 应绑定成功者 B"
    assert a.stream_calls == 1 and b.stream_calls == 1
    print("✅ 首项 error 事件 → 切换（核心修复）")


def test_direct_raise_and_empty_stream_switch():
    """provider.stream 直抛 / 空流 → 切换（原行为保持）。"""
    from deeparche.llm.fallback import FallbackLLM

    a = _FakeClient(raise_on_stream=RuntimeError("bind failed"))
    b = _FakeClient(events=[_text("B"), _done()])
    events = list(FallbackLLM([a, b]).stream([{"role": "user", "content": "hi"}]))
    assert [e["type"] for e in events] == ["text", "done"]
    print("✅ 直抛 → 切换（原行为）")

    c = _FakeClient(events=[])  # 空流
    d = _FakeClient(events=[_text("D"), _done()])
    events2 = list(FallbackLLM([c, d]).stream([{"role": "user", "content": "hi"}]))
    assert events2[0]["delta"] == "D", "空流应切换"
    print("✅ 空流 → 切换（原行为）")


def test_midstream_error_no_switch():
    """首项正常、流中途 error → 不切换、原样交付（原语义保持）。"""
    from deeparche.llm.fallback import FallbackLLM

    a = _FakeClient(events=[_text("A 已产出"), _err("Stream error: cut")])
    b = _FakeClient(events=[_text("B 不应出现"), _done()])
    llm = FallbackLLM([a, b])
    events = list(llm.stream([{"role": "user", "content": "hi"}]))
    types = [e["type"] for e in events]
    assert types == ["text", "error"], types
    assert llm.active_provider is a, "首项成功后绑定 A（不因流中断切换）"
    assert b.stream_calls == 0, "B 不应被调用（不重发——防重复输出）"
    print("✅ 流中途 error → 不切换（原语义）")


def test_all_establish_failures_deliver_last_event():
    """全 provider 建立失败 → 交付末位 error 事件（不抛——loop 语义不变）。"""
    from deeparche.llm.fallback import FallbackLLM

    a = _FakeClient(events=[_err("err A")])
    b = _FakeClient(events=[_err("err B")])
    llm = FallbackLLM([a, b])
    events = list(llm.stream([{"role": "user", "content": "hi"}]))
    assert len(events) == 1 and events[0]["type"] == "error", events
    assert "err B" in events[0]["delta"], "应交付末位（信息最新）"
    assert llm.active_provider is None, "全失败不应绑定"
    print("✅ 全失败 → 末位 error 事件（active=None）")


def test_complete_path_unchanged():
    """complete()：异常切换 + 全失败抛最后异常（原语义保持）。"""
    from deeparche.llm.fallback import FallbackLLM

    a = _FakeClient(complete_exc=RuntimeError("a fail"))
    b = _FakeClient(complete_result=("内容", [], None, "", "stop"))
    llm = FallbackLLM([a, b])
    out = llm.complete([{"role": "user", "content": "hi"}])
    assert out[0] == "内容" and llm.active_provider is b

    c = _FakeClient(complete_exc=RuntimeError("c fail"))
    d = _FakeClient(complete_exc=RuntimeError("d fail"))
    llm2 = FallbackLLM([c, d])
    try:
        llm2.complete([{"role": "user", "content": "hi"}])
        assert False, "全失败应抛"
    except RuntimeError as exc:
        assert "d fail" in str(exc), "应抛最后一个异常"
    print("✅ complete() 语义（切换 + 末尾异常）")


if __name__ == "__main__":
    tests = [
        test_first_error_event_switches,
        test_direct_raise_and_empty_stream_switch,
        test_midstream_error_no_switch,
        test_all_establish_failures_deliver_last_event,
        test_complete_path_unchanged,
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
        print(f"\nFallbackLLM: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\nFallbackLLM 故障转移全部通过 ✅（{len(tests)} 项）")
