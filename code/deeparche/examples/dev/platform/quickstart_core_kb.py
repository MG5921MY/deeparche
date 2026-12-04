"""
Quickstart：core-only 完整小应用——知识库问答 harness（2026-09-10）

场景：只用 core（内核六件事）+ llm 协议层，不引入 orch/api/cli——
适合嵌入式/研究/教学，或你想完全自控每一层组件的场合。

本示例是一条可复制的 core-only 闭环（分层二次开发试验收编）：
    模型接入（build_adapter + LLMClient——core 层唯一"外部"依赖）
    → 工具注册（kb_search 自定义工具——Tool = name + description + schema + fn）
    → 上下文（ContextManager——system 缓存友好）
    → 循环（AgentLoop.run_stream——工具调用两轮后收敛）
    → 观测（AgentHook 统计 LLM 调用次数——不侵入内核）

你需要自理的部分（core 定位 = 只做内核六件事）：
- 会话持久化 / 成本跟踪 / 审批闭环 / 多轮历史管理——这些属于 orch 层；
完整装配路线见 platform/quickstart_orchestrator.py（build_agent）与
product/quickstart_resume.py（续接）。

运行：
    python code/deeparche/examples/dev/platform/quickstart_core_kb.py "子代理是什么？"
    API 环境变量：API_KEY / OPENAI_BASE_URL / MODEL / PROTOCOL
    （无 API_KEY 时走 MockLLM 演示——事件链路一致，不发起网络请求）
"""

import os
import sys

try:
    sys.stdout.reconfigure(errors="replace")
    sys.stderr.reconfigure(errors="replace")
except (AttributeError, ValueError):
    pass

from deeparche.core.context import ContextManager
from deeparche.core.hooks import AgentHook, HookContext
from deeparche.core.loop import AgentLoop
from deeparche.core.tools import ToolRegistry
from deeparche.core.types import StreamEvent, Usage
from deeparche.llm.adapter import build_adapter
from deeparche.llm.client import LLMClient


# ============================================================
# 0. 知识库数据（真实项目里来自文件/数据库——本示例内联保持自包含）
# ============================================================
KB = [
    {"id": "kb-1", "title": "Harness 与 Agent",
     "text": "Harness = Context Manager + Tool Registry + Agent Loop；"
             "Agent = Harness + LLM。内核只做六件事：循环、上下文状态、"
             "工具注册表、模型接入点、审批强制点、终止条件。"},
    {"id": "kb-2", "title": "子代理",
     "text": "子代理 = 完整主代理实例：独立上下文、独立工具视图、可换模型、"
             "独立成本记账；审批逐层上浮到主代理/用户。"},
    {"id": "kb-3", "title": "上下文缓存友好",
     "text": "system 消息会话内字节级固定（服务端前缀缓存永远命中）；"
             "动态内容经用户消息前缀注入（inject / inject_persistent），"
             "不污染 system；persistent 只放短摘要/锚点。"},
    {"id": "kb-4", "title": "五层架构",
     "text": "core（内核，仅标准库）/ llm（三协议适配）/ orch（装配与编排）"
             "/ api（展示服务契约）/ cli（展示层）。依赖方向单向。"},
    {"id": "kb-5", "title": "工具契约",
     "text": "Tool = name + description + schema + fn；命令同构为第二条通道"
             "（CommandDef）。内置工具只是普通注册项，可整体替换。"},
]


def kb_search(query: str = "") -> str:
    """知识库检索：关键词重叠打分，返回得分最高的前 2 条原文。"""
    q = set((query or "").lower())
    scored = []
    for item in KB:
        hay = (item["title"] + item["text"]).lower()
        score = sum(1 for ch in q if ch in hay)
        scored.append((score, item))
    scored.sort(key=lambda x: -x[0])
    hits = [f"[{it['id']}] {it['title']}：{it['text']}"
            for s, it in scored[:2] if s > 0] or ["（未命中任何条目）"]
    return "\n".join(hits)


# ============================================================
# 1. 模型接入——core-only 的标准做法：build_adapter + LLMClient
# ============================================================
def make_llm() -> LLMClient:
    """真实模型接入。

    build_adapter 是 llm 层唯一构造入口（2026-09-10 单源收敛）：
    protocol ∈ compatible / responses / claude 三协议在此切换；
    thinking 需要推理内容时传 ThinkingConfig(enabled=True)。
    """
    adapter = build_adapter(
        protocol=os.environ.get("PROTOCOL", "compatible"),
        base_url=os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1"),
        api_key=os.environ.get("API_KEY", ""),
        model=os.environ.get("MODEL", "mimo-v2.5"),
    )
    return LLMClient(adapter)


# ============================================================
# 2. 工具注册——能力扩展：Tool = name + description + schema + fn
# ============================================================
def make_tools() -> ToolRegistry:
    registry = ToolRegistry()
    registry.add(
        name="kb_search",
        description="知识库检索（关键词匹配，返回最相关条目的原文）",
        parameters={"type": "object",
                    "properties": {"query": {"type": "string",
                                             "description": "检索关键词"}},
                    "required": ["query"]},
        fn=kb_search,
        read_only=True,
    )
    return registry


# ============================================================
# 3. 上下文——缓存友好的 system + 历史（内核一等公民）
# ============================================================
def make_context() -> ContextManager:
    return ContextManager(system_message=(
        "你是知识库问答助手。回答前必须调用 kb_search 检索；"
        "回答只依据检索结果，找不到就明确说未收录。"))


# ============================================================
# 4. 观测——AgentHook 统计 LLM 调用次数（不侵入内核）
# ============================================================
class TraceHook(AgentHook):
    """内核级观测：统计 LLM 调用次数（HookContext 由内核注入）。"""

    def __init__(self) -> None:
        self.llm_calls = 0

    def before_llm_call(self, ctx: HookContext, messages: list[dict]):
        self.llm_calls += 1
        return None  # None = 不修改


# ============================================================
# 5. 组装主循环——Agent = Harness + LLM（核心只此一步）
# ============================================================
def make_loop(llm, hook: TraceHook) -> AgentLoop:
    return AgentLoop(
        llm=llm,
        context=make_context(),
        tools=make_tools(),
        max_turns=6,
        hooks=[hook],
    )


# ============================================================
# 无 API Key 演示：MockLLM（事件链路与真实一致）
# ============================================================
class MockLLM:
    """首轮调用 kb_search（演示工具轮），次轮收敛回答。"""

    def __init__(self) -> None:
        self._turn = 0

    def stream(self, messages, tools=None, capabilities=None):
        self._turn += 1
        if self._turn == 1:
            yield StreamEvent(type="tool_call", tool_call={
                "id": "c1", "name": "kb_search",
                "arguments": {"query": "子代理 独立上下文"}})
            yield StreamEvent(type="done")
        else:
            yield StreamEvent(
                type="text",
                delta="（MockLLM 演示）子代理是完整主代理实例——"
                      "独立上下文/工具/模型/成本，审批逐层上浮。")
            yield StreamEvent(type="done", usage=Usage(
                input_tokens=120, output_tokens=30, cache_read_tokens=80))

    def complete(self, messages, tools=None, capabilities=None):
        """非流式（压缩摘要等场景——LLMProtocol 契约）。"""
        return ("（MockLLM 演示回答）", None, None, None, None)


# ============================================================
# 6. 运行——流式消费 + trace 输出
# ============================================================
def main() -> None:
    question = sys.argv[1] if len(sys.argv) > 1 else "子代理是什么？"
    has_key = bool(os.environ.get("API_KEY"))
    llm = make_llm() if has_key else MockLLM()
    hook = TraceHook()
    loop = make_loop(llm, hook)

    answer, used_tools = "", []
    for ev in loop.run_stream(question):
        if ev.type == "tool_call":
            used_tools.append(ev.tool_name)
            print(f"  [tool] {ev.tool_name}({ev.tool_arguments})")
        elif ev.type == "text":
            answer += ev.delta or ""
        elif ev.type == "done":
            answer = ev.content or answer

    print(f"\n{answer}")
    print(f"\n[trace] llm_calls={hook.llm_calls} tools={used_tools}")
    print("[note] core-only：成本/会话/审批自理——完整装配见 "
          "platform/quickstart_orchestrator.py；会话续接见 product/quickstart_resume.py")


if __name__ == "__main__":
    main()
