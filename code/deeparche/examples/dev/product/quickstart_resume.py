"""
Quickstart：会话续接最小配方（product——两段式）——2026-09-12（A′4 简化）

适用场景：
- 你在脚本/服务里长期跑 Agent，需要"进程结束后继续"（会话落盘 → 新进程载入）；
- 你想知道 deeparche.Agent 门面续接（Agent(session_id=...)）内部做了什么。

存储现状（P4 2026-10-22——事件真源）：
- 内容真源 = `<sid>/events.jsonl`（append-only 领域事件，崩溃可重放）；
- `<sid>/session.json` 仅为 UI 索引（system/cost/checkpoint/名称）；
- 续接只从事件重放（无 manifest、无旧 WAL 读取路径）。

与 platform/quickstart_orchestrator.py 的关系：
- 该示例第 3 节演示保存/列表/成本恢复；本示例用 **SessionRuntime** 演示
  "新会话 → 续接 → 继续对话"的完整两段式。恢复的**核心原语**在平台单源
  （session 状态 + rebuild_core + 成本原地恢复——Agent 门面/服务面走
  SessionRuntime.open）；CLI 在其上追加产品语义（预设身份/倾向重放/
  软回退视图/供应商-模型恢复），第三方前端可按需复用同一原语。

关键 API：
- SessionRuntime.open(components, store)                  → 新会话
- SessionRuntime.open(components, store, session_id)     → 续接（单源恢复：
  session 状态 + rebuild_core + 成本原地恢复）
- rt.run(prompt)                                         → 一轮（自动落盘）

运行方式：
    python code/deeparche/examples/dev/product/quickstart_resume.py
    （无 API Key 时用 MockLLM 演示完整两段式链路，事件与真实一致）

生产提示：真实场景两个阶段通常在不同进程/时间执行——store 换成你的
SessionStore（协议实现）即可；多轮直接对同一 rt 多次 run。
"""

import os
import sys
import tempfile
from pathlib import Path

try:
    sys.stdout.reconfigure(errors="replace")
    sys.stderr.reconfigure(errors="replace")
except (AttributeError, ValueError):
    pass

from deeparche.orch.bootstrap import AgentComponents, build_agent
from deeparche.orch.runtime import SessionRuntime


# ============================================================
# 1. 装配（orch 官方入口——内置工具经回调注入）
# ============================================================
def assemble() -> AgentComponents:
    """一键装配（与 platform/quickstart_orchestrator.py 同一入口 build_agent）。"""
    from deeparche.product import register_product_tools, resolve_work_dir

    # 工作目录**单源**（F7 2026-10-13）：此前 loop 锚 `os.getcwd()`、工具注册
    # 又各自 `os.getcwd()`——同一装配里两处各取一次，路径锚分叉的温床。
    wd = resolve_work_dir()
    return build_agent(
        api_key=os.environ.get("API_KEY") or "demo-key",
        base_url=os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1"),
        model=os.environ.get("MODEL", "mimo-v2.5-pro"),
        protocol=os.environ.get("PROTOCOL", "compatible"),
        max_turns=10,
        work_dir=wd,
        register_tools=lambda reg: register_product_tools(reg, wd),
    )


# ============================================================
# 无 API Key 演示：MockLLM（链路与真实完全一致）
# ============================================================
from deeparche.core.types import StreamEvent as SE, Usage


class MockLLM:
    """模拟 LLM：stream + complete 完整实现 LLMProtocol 契约。"""

    def stream(self, messages, tools=None, capabilities=None):
        yield SE(type="text", delta="（MockLLM 演示回答）Agent = Harness + LLM。")
        yield SE(type="done", usage=Usage(
            input_tokens=80, output_tokens=20, cache_read_tokens=40))

    def complete(self, messages, tools=None, capabilities=None):
        return ("（MockLLM 演示回答）", None, None, None, None)


def main() -> None:
    has_key = bool(os.environ.get("API_KEY"))
    # 演示用临时目录；生产用默认 .deeparche/sessions/（或自行指定绝对路径）
    from deeparche.product import make_session_store
    store = make_session_store(Path(tempfile.mkdtemp()) / "sessions")

    # ---------- 第一段：新会话 → 对话 → 自动落盘 ----------
    print("[1] 新会话（build_agent 装配 + SessionRuntime.open）")
    comp = assemble()
    if not has_key:
        comp.loop.llm = MockLLM()  # 演示模式（事件与真实一致）
    rt = SessionRuntime.open(comp, store)
    result = rt.run("用一句话说明 Agent 与 Harness 的关系。")
    print(f"    {result.final_content}")
    if result.usage is not None:
        print(f"    [usage] in={result.usage.input_tokens} "
              f"out={result.usage.output_tokens}")
    if result.cost is not None and result.cost.total_by_unit:
        print(f"    [cost] {dict(result.cost.total_by_unit)}")
    sid = rt.session_id
    print(f"[2] 已落盘 {sid}（{len(rt.messages_log)} 条消息）")

    # ---------- 第二段：模拟新进程——载入 → 续接（单源恢复）→ 继续 ----------
    print("[3] 新进程载入并续接（SessionRuntime.open(session_id)）")
    comp2 = assemble()
    if not has_key:
        comp2.loop.llm = MockLLM()
    rt2 = SessionRuntime.open(comp2, store, sid)
    print(f"    历史 {len(rt2.messages_log)} 条消息；成本累计 "
          f"{rt2.components.cost_tracker.total.total_tokens} tokens 已恢复")
    result2 = rt2.run("接着上文：给一个具体例子。")
    print(f"    {result2.final_content}")
    print(f"[4] 续接结果已落盘（{len(rt2.messages_log)} 条消息）")


if __name__ == "__main__":
    main()
