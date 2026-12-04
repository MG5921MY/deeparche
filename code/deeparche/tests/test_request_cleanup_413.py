"""413 请求体恢复（PLAN-000073）——分类 / 字节进展 / 一次重试。

覆盖：
- `_classify_llm_exc` 的 `payload_too_large` 语义（检测仍来自供应商响应）；
- `measure_serialized_payload_bytes` 只用于**413 后**的进展判断；
- 已送达历史媒体在 413 后被清理，请求投影变小并只重试一次；
- 413 仍失败时不重复同一 body / 不无限清理；
- 无可清理历史时不产生 cleanup 事件（保留既有 reclaim/错误路径）。
"""

import sys
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402

from deeparche.core.context import (  # noqa: E402
    KIND_CLEANUP,
    ContextManager,
)
from deeparche.core.loop import AgentLoop  # noqa: E402
from deeparche.core.request_cleanup import (  # noqa: E402
    CleanupSettings,
    measure_serialized_payload_bytes,
)
from deeparche.core.tools import ToolRegistry  # noqa: E402
from deeparche.core.types import Part, StreamEvent, Turn, Usage  # noqa: E402


class ScriptedLLM:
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


def _reject(*, payload_flag: bool = True):
    return [StreamEvent(
        type="error",
        delta="Stream error: Request body is 32.0 MB over the 32 MB limit",
        extra={"error_code": "request_rejected", "reclaimable": True,
               "status": 413, "payload_too_large": payload_flag})]


def _final(text="ok"):
    return [StreamEvent(type="text", delta=text),
            StreamEvent(type="done", content=text,
                        usage=Usage(input_tokens=5, output_tokens=2))]


def _ctx(*, auto_mode: str = "on_413") -> ContextManager:
    return ContextManager("SYS", cleanup=CleanupSettings(
        enabled=True, manual_categories=("media", "tool_results"),
        auto_mode=auto_mode, auto_categories=("media",),
        auto_older_than_turns=12))


def _seed_delivered_media(ctx: ContextManager, b64: str = "QQ" * 4000):
    ctx.add_user("history", [Part(type="media", media_base64=b64,
                                  mime_type="image/png",
                                  media_path="/tmp/big.png")])
    ctx.add_assistant(Turn(role="assistant",
                           parts=[Part(type="text", text="seen")]))
    ctx.build_messages(mark_sent=True)
    ctx.mark_delivered()


def test_classify_payload_too_large():
    from deeparche.llm.client import _classify_llm_exc

    class E(Exception):
        def __init__(self, msg, status=None):
            super().__init__(msg)
            self.status_code = status

    assert _classify_llm_exc(E("x", 413))["payload_too_large"]
    assert _classify_llm_exc(E("x", 413))["reclaimable"]
    assert _classify_llm_exc(E("payload too large"))["payload_too_large"]
    assert not _classify_llm_exc(E("connection reset by peer"))[
        "payload_too_large"]
    assert not _classify_llm_exc(E("x", 500))["payload_too_large"]
    print("✅ 413 分类（payload_too_large，与 reclaimable 并存）")


def test_measure_serialized_payload_bytes():
    from deeparche.core.context import RequestProjector
    turns = [Turn(role="user", parts=[Part(type="text", text="hi")])]
    view = RequestProjector.project("SYS", [], turns)
    n = measure_serialized_payload_bytes(view)
    assert n > 0
    big = RequestProjector.project(
        "SYS", [],
        [Turn(role="user", parts=[
            Part(type="media", media_base64="QQ" * 4000,
                 mime_type="image/png")])])
    assert measure_serialized_payload_bytes(big) > n
    print("✅ measure_serialized_payload_bytes（base64 进入测量）")


def test_413_cleanup_then_retry_once():
    ctx = _ctx()
    _seed_delivered_media(ctx)
    current_b64 = "Q0M="
    llm = ScriptedLLM([_reject(), _final("done")])
    loop = AgentLoop(llm=llm, context=ctx, tools=ToolRegistry(),
                     capabilities={"modalities": ("text", "image")})
    events = list(loop.run_stream(
        "new question",
        [Part(type="media", media_base64=current_b64,
              mime_type="image/png")]))
    assert len(llm.calls) == 2, "413 清理后只应重试一次"
    first_text = str(llm.calls[0]["messages"])
    second_text = str(llm.calls[1]["messages"])
    assert "QQ" * 4000 in first_text
    assert "QQ" * 4000 not in second_text
    assert "media omitted" in second_text
    # 当前用户媒体是硬保护——清理后仍必须在请求里
    assert current_b64 in second_text
    assert sum(1 for e in ctx.events if e.kind == KIND_CLEANUP) == 1
    warns = [e for e in events if e.type == "warn"
             and (e.extra or {}).get("cleanup")]
    assert warns, "清理必须可见（warn + cache_cold/bytes）"
    assert warns[0].extra.get("after_bytes") < warns[0].extra.get("before_bytes")
    assert any(e.type == "done" for e in events)
    print("✅ 413 → 历史媒体清理 → 一次重试（after < before）")


def test_413_second_failure_does_not_repeat_cleanup():
    ctx = _ctx()
    _seed_delivered_media(ctx)
    llm = ScriptedLLM([_reject(), _reject()])
    loop = AgentLoop(llm=llm, context=ctx, tools=ToolRegistry(),
                     capabilities={"modalities": ("text", "image")})
    events = list(loop.run_stream("new question"))
    assert len(llm.calls) == 2
    assert sum(1 for e in ctx.events if e.kind == KIND_CLEANUP) == 1
    assert any(e.type == "error" for e in events), "仍失败必须可见"
    # 第二次不能又用同一个（已清理）body 之外的第三个 body
    assert "media omitted" in str(llm.calls[1]["messages"])
    print("✅ 413 仍失败：不重复清理/不重复同一 body，失败可见")


def test_413_no_history_keeps_existing_path():
    ctx = _ctx()
    ctx.add_user("only current")
    llm = ScriptedLLM([_reject()])
    loop = AgentLoop(llm=llm, context=ctx, tools=ToolRegistry())
    events = list(loop.run_stream("new question"))
    assert len(llm.calls) == 1
    assert not any(e.kind == KIND_CLEANUP for e in ctx.events)
    assert any(e.type == "error" for e in events)
    print("✅ 无可清理历史：零 cleanup 事件，错误可见")


if __name__ == "__main__":
    setup_stdout()
    fns = [v for k, v in sorted(globals().items())
           if k.startswith("test_") and callable(v)]
    failed = 0
    for fn in fns:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    if failed:
        print(f"413 cleanup 测试: {len(fns) - failed}/{len(fns)} 通过，"
              f"{failed} 失败")
        sys.exit(1)
    print(f"413 cleanup 测试全部通过 ✅（{len(fns)} 项）")
