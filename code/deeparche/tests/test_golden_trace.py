"""黄金轨迹（Golden Trace）——重构行为等价“绝对测谎仪”（Phase 4/5 收尾）。

三组哈希逐字节锁定：
1. 事件流序列 sha256（type/delta/content/finish/tool_call/usage 规范化）；
2. 模型 messages 字节 sha256（`context.build_messages(mark_sent=False)` JSON）；
3. 终端渲染投影 sha256（text 增量拼接 + tool_result + done 标记）。

场景：
- G1 多轮工具调用（2 次工具往返 + 最终文本）；
- G2 完整装配的子代理嵌套（SubAgentManager 全链路——子代理=完整主代理实例）；
- G3 LLM error 后恢复（error 透传 → 下一轮正常完成）。

录制模式：`GOLDEN_RECORD=1 python tests/test_golden_trace.py` 打印哈希；
默认模式断言哈希与 `_EXPECTED` 逐字节一致。

运行：python tests/test_golden_trace.py
"""

import hashlib
import json
import os
import sys
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout, scratch_path  # noqa: E402
from deeparche.tests.support.subagent_fixture import with_assembler
from deeparche.tests._config_fixture import write_config  # noqa: E402

from deeparche.builtin.subagent_tool import register_subagent_tool  # noqa: E402
from deeparche.core.context import ContextManager  # noqa: E402
from deeparche.core.loop import AgentLoop  # noqa: E402
from deeparche.core.permission import Rule  # noqa: E402
from deeparche.core.tools import ToolRegistry  # noqa: E402
from deeparche.core.types import StreamEvent, Usage  # noqa: E402
from deeparche.orch.subagent import (  # noqa: E402
    SubAgentConfig,
    SubAgentDeps,
    SubAgentManager,
    SubAgentPolicy,
)
from deeparche.product.orch.approval import make_checker  # noqa: E402

_RECORD = os.environ.get("GOLDEN_RECORD") == "1"


class ScriptedLLM:
    """脚本化假 LLM：每次 .stream() 依序弹出一段事件脚本。"""

    def __init__(self, scripts):
        self.scripts = list(scripts)
        self.calls = []

    def stream(self, messages, tools=None, capabilities=None, reasoning=()):
        self.calls.append({"messages": list(messages), "tools": tools,
                           "reasoning": tuple(reasoning)})
        script = self.scripts.pop(0)
        if callable(script):
            script = script()
        for ev in script:
            yield ev


class _ChildScriptedLLM:
    """子代理脚本 LLM（轮次脚本：("tool", tc) / ("text", s) / ("reasoning", s)）。"""

    def __init__(self, script, usage=None):
        self._script = list(script or [])
        self._turn = 0
        self._usage = usage or Usage(input_tokens=10, output_tokens=5)

    def stream(self, messages, tools=None, capabilities=None):
        self._turn += 1
        if self._turn <= len(self._script):
            for item in self._script[self._turn - 1]:
                kind = item[0]
                if kind == "tool":
                    yield StreamEvent(type="tool_call", tool_call=item[1])
                elif kind == "text":
                    yield StreamEvent(type="text", delta=item[1])
                elif kind == "reasoning":
                    yield StreamEvent(type="reasoning", delta=item[1])
            yield StreamEvent(type="done", usage=self._usage)
        else:
            yield StreamEvent(type="text", delta=f"最终回答（turn {self._turn}）")
            yield StreamEvent(type="done", usage=self._usage)


def _mk_loop(scripts, *, tools_registry=None, **kw):
    ctx = ContextManager(system_message="sys")
    tools = tools_registry if tools_registry is not None else ToolRegistry()
    llm = ScriptedLLM(scripts)
    loop = AgentLoop(llm=llm, context=ctx, tools=tools, **kw)
    llm._loop = loop
    return loop, llm, ctx


def _event_payload(events):
    out = []
    for e in events:
        tc = getattr(e, "tool_call", None)
        usage = getattr(e, "usage", None)
        out.append({
            "type": e.type,
            "delta": getattr(e, "delta", None),
            "content": getattr(e, "content", None),
            "finish": getattr(e, "finish_reason", None),
            "tool_call": ({"name": tc.get("name"), "arguments": tc.get("arguments"),
                           "id": tc.get("id")} if isinstance(tc, dict) else None),
            "usage": ({"in": usage.input_tokens, "out": usage.output_tokens}
                      if usage is not None else None),
            "error": getattr(e, "error", None),
        })
    return out


def _render_projection(events):
    parts = []
    for e in events:
        if e.type == "text" and getattr(e, "delta", None):
            parts.append(e.delta)
        elif e.type == "tool_result":
            parts.append(f"[tool:{getattr(e, 'name', None)}:{getattr(e, 'status', None)}]")
        elif e.type == "error":
            parts.append(f"[error:{getattr(e, 'error', None)}]")
        elif e.type == "done":
            parts.append(f"[done:{getattr(e, 'finish_reason', None)}]")
    return "".join(parts)


def _h(obj):
    return hashlib.sha256(
        json.dumps(obj, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()


def _messages_hash(ctx):
    return _h(ctx.build_messages(mark_sent=False))


def _trace(events, ctx):
    return {
        "events": _h(_event_payload(events)),
        "messages": _messages_hash(ctx),
        "render": _h(_render_projection(events)),
    }


def _check(name, trace):
    if _RECORD:
        print(f"RECORD {name}: {json.dumps(trace, sort_keys=True)}")
        return
    expected = _EXPECTED[name]
    assert trace == expected, f"{name} 黄金轨迹漂移:\n实际 {trace}\n预期 {expected}"
    print(f"✅ {name} 黄金轨迹锁定")


# ============================================================
# G1 多轮工具调用（2 次工具往返 + 最终文本）
# ============================================================

def test_g1_multi_tool_roundtrip():
    registry = ToolRegistry()
    registry.add(
        name="echo_tool", description="回显",
        parameters={"type": "object", "properties": {"x": {"type": "string"}},
                    "required": ["x"]},
        fn=lambda x: f"echo:{x}", read_only=True, risk_level="low",
    )
    scripts = [
        [StreamEvent(type="tool_call",
                     tool_call={"name": "echo_tool", "id": "c1", "arguments": {"x": "a"}}),
         StreamEvent(type="done", content="", finish_reason="tool_calls",
                     usage=Usage(input_tokens=10, output_tokens=1))],
        [StreamEvent(type="tool_call",
                     tool_call={"name": "echo_tool", "id": "c2", "arguments": {"x": "b"}}),
         StreamEvent(type="done", content="", finish_reason="tool_calls",
                     usage=Usage(input_tokens=20, output_tokens=2))],
        [StreamEvent(type="text", delta="全部完成"),
         StreamEvent(type="done", content="全部完成",
                     usage=Usage(input_tokens=30, output_tokens=3))],
    ]
    loop, _, ctx = _mk_loop(scripts, tools_registry=registry)
    events = list(loop.run_stream("跑两轮工具"))
    trace = _trace(events, ctx)
    _check("G1", trace)


# ============================================================
# G2 完整装配的子代理嵌套（对等实例语义）
# ============================================================

def _make_parent():
    """父级完整装配：registry（file_read + subagent 工具）+ 真实 AgentLoop + 审批。"""
    registry = ToolRegistry()
    registry.add(
        name="file_read", description="读取文件",
        parameters={"type": "object", "properties": {"path": {"type": "string"}},
                    "required": ["path"]},
        fn=lambda path: f"内容: {path}", read_only=True, risk_level="low",
        path_args=("path",),
    )
    wd = scratch_path("golden_wd_")
    write_config(wd, "permissions.toml", "[approval]\ntool_confirmation = true\n")
    safety = make_checker(wd, require_approval=True, include_user=False,
                          extra_rules=[Rule("subagent", None, "allow")])
    context = ContextManager(system_message="父系统消息（缓存红线锚点）")
    loop = AgentLoop(llm=None, context=context, tools=registry, safety_checker=safety)
    from deeparche.product.tools.policy import PolicySpec

    configs = {
        "research": SubAgentConfig(
            name="research", description="检索类",
            tool_policy=PolicySpec(only_tools=("file_read",))),
    }
    child_scripts = [
        [("tool", {"name": "file_read", "id": "s1", "arguments": {"path": "x.txt"}})],
        [("text", "子代理完成")],
    ]
    manager = SubAgentManager(
        with_assembler(parent_loop=loop, parent_registry=registry,
                     llm_factory=lambda: _ChildScriptedLLM(child_scripts)),
        SubAgentPolicy(configs=configs, max_concurrent=2, max_total=10),
    )
    register_subagent_tool(registry, manager)
    return loop, registry, context, manager


def test_g2_subagent_nested_full_assembly():
    loop, registry, context, manager = _make_parent()
    approved = {"hit": False}

    def handler(ev):
        approved["hit"] = True
        return "approve"

    result = manager.run_subagent("查资料", "research", confirm_handler=handler)
    assert result.status == "ok", result.output[:200]
    # 子代理=完整主代理实例：真实工具往返 + 独立上下文 + 结构化结果
    assert "子代理完成" in result.output
    trace = {
        "result": _h({"status": result.status, "output": result.output,
                      "approved": approved["hit"]}),
        "messages": _messages_hash(context),
        "parent_tools": _h(sorted(registry.names)),
    }
    _check("G2", trace)


# ============================================================
# G3 LLM error 后恢复
# ============================================================

def test_g3_error_recovery():
    def err_turn():
        return [StreamEvent(type="error", delta="boom",
                            usage=Usage(input_tokens=5, output_tokens=0))]

    scripts = [err_turn(),
               [StreamEvent(type="text", delta="恢复成功"),
                StreamEvent(type="done", content="恢复成功",
                            usage=Usage(input_tokens=8, output_tokens=4))]]
    loop, _, ctx = _mk_loop(scripts)
    events = list(loop.run_stream("第一轮"))
    events += list(loop.run_stream("第二轮"))
    trace = _trace(events, ctx)
    _check("G3", trace)



# ============================================================
# G4 Claude thinking signature 旁路（下一轮请求）
# ============================================================

def test_g4_thinking_signature_sidecar():
    from types import SimpleNamespace
    from deeparche.llm.adapter import ProtocolAdapter, ThinkingConfig

    scripts = [
        [StreamEvent(type="reasoning", delta="需要思考"),
         StreamEvent(type="reasoning_signature", thinking_signature="SIG-G4"),
         StreamEvent(type="done", content="",
                     usage=Usage(input_tokens=10, output_tokens=2))],
        [StreamEvent(type="text", delta="回答"),
         StreamEvent(type="done", content="回答",
                     usage=Usage(input_tokens=20, output_tokens=3))],
    ]
    loop, llm, ctx = _mk_loop(scripts)
    list(loop.run_stream("q1"))
    list(loop.run_stream("q2"))
    view = ctx.build_request(mark_sent=False)

    # 通用 messages 不出现签名；旁路携带 assistant ordinal + block
    assert "SIG-G4" not in json.dumps(view.messages, ensure_ascii=False)
    assert view.reasoning and view.reasoning[0].assistant_ordinal == 0
    assert view.reasoning[0].blocks[0].signature == "SIG-G4"

    # Claude wire：adapter 才把旁路降维成 thinking+signature
    captured = {}

    class FakeSDK:
        class messages:
            @staticmethod
            def create(**kw):
                captured.update(kw)
                usage = SimpleNamespace(
                    input_tokens=1, output_tokens=1,
                    cache_read_input_tokens=0,
                    cache_creation_input_tokens=0,
                    output_tokens_details=None)

                class E:
                    def __init__(self, type, **extra):
                        self.type = type
                        self.__dict__.update(extra)

                return iter([E("message_start", message=E("m", usage=usage)),
                             E("message_stop")])

    adapter = ProtocolAdapter(protocol="claude", base_url="https://x.invalid",
                              api_key="k", model="m",
                              max_output_tokens=8192,
                              thinking=ThinkingConfig(enabled=False))
    adapter._sdk = lambda: FakeSDK()
    list(adapter.chat_stream(view.messages, reasoning=view.reasoning))
    claude_messages = captured["messages"]
    assert any(b.get("type") == "thinking" and b.get("signature") == "SIG-G4"
               for m in claude_messages if isinstance(m.get("content"), list)
               for b in m["content"]), claude_messages

    trace = {
        "messages": _h(view.messages),
        "reasoning": _h([[a.assistant_ordinal,
                          [[b.text, b.signature] for b in a.blocks]]
                         for a in view.reasoning]),
        "claude_wire": _h(claude_messages),
    }
    _check("G4", trace)


_EXPECTED = {
    # G1/G3 events 哈希随 2026-12-13 step_ready 事件扩展更新（assistant
    # durable 后新增引用事件）；messages/render 逐字节不变。
    "G1": {"events": "6c39f800808bf22fca8cea6ba9c8827e1407b48c39fbed68a8c12d2491965a6a",
           "messages": "93129445967fa64a445c2ee883dd5fc8ca6d3f51002ddca9a6db5c7217a74cf0",
           "render": "bbbbd0542f35bd193ab45fde9c1ec2edb40f7c0aa98ef53cd77308ef48eb393d"},
    "G2": {"result": "26c1520e343b045412dd0e4fbc6e0dcad2dcaaed4bc5289bf91a8db8d57be08f",
           "messages": "4a0c5a95024bc16637784407732d7bd93ef365ebfed4726e50608b1e84d90223",
           "parent_tools": "faf15c588eb99dbb01a95fbfec255eef46a094c7bca43af55b29cb096a578528"},
    # G4 是 reasoning-only assistant：严格形状为 content:""（旧哈希锁定
    # content:null）；这里只做严格形状的机械闭包更新，不削弱断言。
    "G4": {"messages": "b3d9cedc82f875caa884d214fe2441050c84682cb08299c6c76f23f092fc0718",
           "reasoning": "d94d7fc506dd90d6f6a9c90d8a94b7abbfb9d3681afcce30c02321ae8d8fa49b",
           "claude_wire": "af6e25904a226aa96cec6d1aaa5fc57fd9b0897b25cfc2a7e4167a5e17970593"},
    "G3": {"events": "82ef04b5425b8d57a80ce169f6fef9ee723c807c28352347baa1ca6b47772fdd",
           "messages": "f2fc7ba163b7649336178daa576f37ae066f11d8f914d7d899d2be291c1ef841",
           "render": "3692c57324a2dba1d557ad725b316726611e2f949433d1778517a58c59440de0"},
}

if __name__ == "__main__":
    setup_stdout()
    tests = [
        test_g1_multi_tool_roundtrip,
        test_g2_subagent_nested_full_assembly,
        test_g3_error_recovery,
        test_g4_thinking_signature_sidecar,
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
        print(f"\n黄金轨迹: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\n黄金轨迹测试全部通过 ✅（{len(tests)} 项）")
