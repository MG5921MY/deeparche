"""共享压测夹具：MockProvider + AgentLoop + run_turn + 可选真实存储链。

只读：所有 session_mgr 保存都是 no-op；不写任何仓库/用户文件。
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from deeparche.core.context import ContextManager
from deeparche.core.loop import AgentLoop
from deeparche.core.tools import ToolRegistry
from deeparche.core.types import StreamEvent, Usage
from deeparche.orch.turn import run_turn
from deeparche.orch.service.stream import StreamSession
from deeparche.product.orch.system_notice import wrap

from mock_provider import MockProvider, PrefixAuditor


class FakeSession:
    def __init__(self) -> None:
        self.system_message = "MOCK-SYSTEM"
        self.checkpoint: dict = {}


class FakeSessionMgr:
    def save(self, *args: Any, **kwargs: Any) -> None:
        return None

    def save_index(self, *args: Any, **kwargs: Any) -> None:
        return None


class FakeComponents:
    after_turn = None


class FakeBackground:
    def __init__(self, results: list[str]) -> None:
        self._results = list(results)

    def drain_results(self) -> list[str]:
        out = self._results
        self._results = []
        return out

    def tick(self) -> None:
        return None


def _tool_defs(ctx: ContextManager, provider: MockProvider) -> ToolRegistry:
    reg = ToolRegistry()

    def probe(big: bool = False, inject: bool = False,
              special: bool = False, huge: int = 0) -> str:
        if inject:
            ctx.inject(wrap("background", "MOCK-BACKGROUND"))
            provider.cause = "inject"
        if huge:
            return "HUGE-" + ("H" * int(huge))
        if big:
            return "BIG-" + ("x" * 120_000)
        if special:
            # 极端转义/多字节/控制字符/超长行——JSON 往返必须逐字节保持
            return ("quotes:\" ' \\ backslash\nnewline\ttab\r\n"
                    "emoji:🤖🧪 CJK:中文𠮷 U+2028:\u2028 "
                    "ctrl:\x01\x1f combine:e\u0301 "
                    + "长" * 4000)
        return "ok"

    reg.add(name="probe", description="mock probe",
            parameters={"type": "object", "properties": {
                "big": {"type": "boolean"},
                "inject": {"type": "boolean"},
                "special": {"type": "boolean"},
                "huge": {"type": "integer"},
                "calls": {"type": "array"},
                "cancel": {"type": "boolean"},
            }},
            fn=probe, read_only=True)
    return reg


def _usage(provider: MockProvider, output_tokens: int = 1) -> Usage:
    """Mock usage：可按当前请求消息估算输入 token（生产压缩 fixture 用）。"""
    fn = getattr(provider, "usage_fn", None)
    messages = provider.last_messages or []
    input_tokens = (max(1, int(fn(messages))) if callable(fn) else 10)
    return Usage(input_tokens=input_tokens, output_tokens=output_tokens)


def _response(provider: MockProvider, rec: Any):
    """每个 user 回合：一次工具调用 + 一次最终文本（可配置为纯文本）。"""
    if provider.turn_calls == 1 and getattr(provider, "next_args", None) is not None:
        args = dict(provider.next_args)
        if args.get("cancel"):
            # 流中取消：首个增量落库后由 loop.cancel() 打断（partial 保存）
            yield StreamEvent(type="text", delta="PARTIAL-CANCEL")
            provider.loop_ref.cancel()
            yield StreamEvent(type="text", delta="SHOULD-NOT-APPEAR")
            yield StreamEvent(type="done", content="SHOULD-NOT-APPEAR")
            return
        calls = args.pop("calls", None)
        if calls:
            for i, call in enumerate(calls):
                payload = dict(call.get("arguments") or {})
                yield StreamEvent(
                    type="tool_call",
                    tool_call={"id": f"c{provider.calls}-{i}",
                               "name": call.get("name", "probe"),
                               "arguments": payload},
                )
            yield StreamEvent(type="done", content="",
                              usage=_usage(provider))
            return
        yield StreamEvent(
            type="tool_call",
            tool_call={"id": f"c{provider.calls}", "name": "probe",
                       "arguments": args},
        )
        yield StreamEvent(type="done", content="", usage=_usage(provider))
        return
    yield StreamEvent(type="text", delta="FINAL")
    yield StreamEvent(type="done", content="FINAL", usage=_usage(provider))


def make_loop_with_context(ctx: ContextManager, provider: MockProvider, *,
                           compaction: Any = None,
                           truncate_limit: int = 0) -> AgentLoop:
    return AgentLoop(provider, ctx, _tool_defs(ctx, provider),
                     compaction=compaction,
                     result_truncate_limit=truncate_limit,
                     max_turns=6,
                     doom_loop_warn_threshold=0,
                     doom_loop_force_end_threshold=0)


def make_loop(auditor: PrefixAuditor | None = None, *,
              compaction: Any = None,
              truncate_limit: int = 0) -> tuple[AgentLoop, ContextManager,
                                                MockProvider, list[dict]]:
    ctx = ContextManager("MOCK-SYSTEM")
    provider = MockProvider(_response, auditor)
    loop = make_loop_with_context(ctx, provider, compaction=compaction,
                                  truncate_limit=truncate_limit)
    provider.loop_ref = loop
    return loop, ctx, provider, []


def run_user(loop: AgentLoop, provider: MockProvider, messages_log: list[dict],
             user_input: str, *, cause: str = "normal",
             tool_args: dict | None = None,
             media_parts: list | None = None) -> Any:
    provider.begin_turn()
    provider.cause = cause
    provider.next_args = tool_args
    session = FakeSession()
    session_mgr = FakeSessionMgr()
    components = FakeComponents()
    args = SimpleNamespace(auto_title=False)
    ctx = loop.context

    def consume(l, user_input_, media_parts, subagent_mgr, cost_tracker,
                messages_log_):
        ss = StreamSession(l, user_input_, media_parts=media_parts,
                           messages_log=messages_log_, subagent_mgr=subagent_mgr)
        for _ in ss:
            pass
        return (ss.last_round_content, messages_log_, ss.reasoning_text, {})

    result = run_turn(
        loop=loop, user_input=user_input, messages_log=messages_log,
        media_parts=media_parts,
        session=session, session_mgr=session_mgr, current_session_id="mock",
        components=components, cost_tracker=None, args=args,
        consume=consume, context=ctx, checkpoint=session.checkpoint,
        title_prompt=None, subagent_mgr=None, snapshot=None,
        revert_finalize=None, user_ts=None, user_extra=None,
    )
    # Phase B：展示缓存由事件 transcript 派生（单一写者=事件）。
    from deeparche.product.orch.transcript_view import refresh_messages_log
    refresh_messages_log(ctx, messages_log)
    return result
