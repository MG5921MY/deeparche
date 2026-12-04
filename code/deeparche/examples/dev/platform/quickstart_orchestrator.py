"""
编排级快速搭建示例 —— 5 分钟搭一个完整 Agent（含会话/MCP/Skill/成本）

适用场景：
- 快速落地：一行 build_agent() 装配全部组件（LLM/工具/会话/上下文/压缩/循环/MCP/Skill/成本）
- 平台级使用：所有路径/策略/凭证显式传入；**不读取产品 .deeparche/deeparche.toml**。
- 与 quickstart_kernel.py 的关系：
      内核示例 = 手动组装每个组件（完全控制，教学）
      本示例   = build_agent 自动装配（编排层，快速落地）
      AgentComponents 里可以拿到全部组件 → 随时回到"内核级"精细控制

运行方式：
    python code/deeparche/examples/dev/platform/quickstart_orchestrator.py
    （无 API Key 时自动演示：装配 → 会话保存 → 恢复 → 成本 → 工具扩展，全链路 mock）

学习路径：按 1→7 顺序阅读。

会话续接（保存 → SessionRuntime.open(session_id) → 继续对话）的完整
两段式配方见 product/quickstart_resume.py——本示例第 3 节只演示保存/列表。
"""

import os
import sys

try:
    sys.stdout.reconfigure(errors="replace")
    sys.stderr.reconfigure(errors="replace")
except (AttributeError, ValueError):
    pass


# ============================================================
# 1. build_agent —— 一键装配（编排层核心）
# ============================================================
from deeparche.orch.bootstrap import AgentComponents, build_agent


def assemble(api_key: str = "") -> AgentComponents:
    """显式参数调用 build_agent；本示例不读取产品配置。

    build_agent 装配的内容（AgentComponents 可全部拿到）：
        adapter/llm      → LLM 连接（三协议）
        tools            → 工具注册表（register_tools 回调注入）
        session/context  → 缓存友好会话（system 消息字节级固定）
        compaction/loop  → 压缩策略 + 主循环（含 doom loop 防护）
        mcp/skill        → 外部能力（从配置自动启动）
        cost_tracker     → 成本跟踪
    """
    # register_tools 回调：编排层不依赖 builtin 层，由调用方注入内置工具
    from deeparche.builtin.file_tools import register_file_tools
    from deeparche.builtin.shell_tool import register_shell_tool
    from deeparche.builtin.repo_map import register_repo_map_tool

    def register_tools(registry) -> None:
        register_file_tools(registry, os.getcwd())  # file_read/write/edit
        register_shell_tool(registry, os.getcwd())  # shell_execute
        register_repo_map_tool(registry, os.getcwd())  # repo_map（项目结构图）

    # build_agent 参数显式集中在这里（也可用 **overrides 覆盖）
    # 注意：build_agent 要求 api_key 非空（安全校验）。演示模式传占位 key，
    # 随后替换为 MockLLM；生产模式传真实 API_KEY。
    return build_agent(
        api_key=api_key or "demo-key",
        base_url=os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1"),
        model=os.environ.get("MODEL", "mimo-v2.5-pro"),
        protocol=os.environ.get("PROTOCOL", "compatible"),
        max_turns=30,
        register_tools=register_tools,     # 内置工具注入
        # 指令与记忆（默认已启用）：
        # - AGENTS.md 指令：新会话加载注入 system；变更时轻量提醒（模型主动读取）
        # - 记忆 = 目录（默认 .deeparche/memory/，project/ + timeline/日期/ 两级）：模型用现有文件工具读写，
        #   人类可读、跨会话持久；变更时轻量提醒，内容不自动注入
        # 指令/记忆目录由调用方显式决定（本示例用平台默认）
        mcp_servers=[],                    # MCP 配置（见第 5 步）
    )


# ============================================================
# 2. 运行 —— 流式消费（与内核示例相同的事件类型）
# ============================================================
from deeparche.core.loop import AgentLoop


def chat(components: AgentComponents, user_input: str) -> str:
    """与 Agent 对话，返回最终回答。"""
    final = ""
    for event in components.loop.run_stream(user_input):
        if event.type == "text":
            print(event.delta, end="", flush=True)
            final += event.delta or ""
        elif event.type == "tool_call":
            print(f"\n  🔧 {event.tool_name}({event.tool_arguments})")
        elif event.type == "tool_result":
            print(f"  ↩️  {event.tool_result[:80]}")
        elif event.type == "done":
            # 成本记账（A′2 2026-09-12）：已由内核 usage_sink 自动完成
            # （build_agent 注入 cost_tracker.add）——消费方不再手工记账
            final = event.content or final
    print()
    return final


# ============================================================
# 3. 会话管理 —— 保存 / 列出 / 恢复（编排层能力）
# ============================================================
from deeparche.orch.session import FileSessionStore


def session_demo(components: AgentComponents, messages: list[dict]) -> None:
    """演示会话持久化（FileSessionStore——会话事件日志 + 索引（.deeparche/sessions/））：

    存储层已接口化（SessionStore 协议）——换后端实现同一协议即可，
    调用方零改动；本示例只演示默认文件后端。
    """
    import tempfile
    from pathlib import Path
    from deeparche.llm.pricing import CostTracker

    demo_dir = Path(tempfile.mkdtemp())  # 演示用临时目录（生产用 .deeparche/）

    # 事件真源（P4 2026-10-22）：消息写 events.jsonl + UI 索引；manifest 已退役
    from deeparche.core.context import ContextManager
    from deeparche.core.types import Part, Turn
    from deeparche.orch.event_journal import EventJournal

    mgr = FileSessionStore(sessions_dir=demo_dir / "sessions")
    sid = components.session.session_id
    system = components.session.system_message
    ctx = ContextManager(system)
    for m in messages:
        text = str(m.get("content") or "")
        if str(m.get("role") or "") == "assistant":
            ctx.add_assistant(Turn(role="assistant",
                                   parts=[Part(type="text", text=text)]))
        else:
            ctx.add_user(text)
    journal = EventJournal(mgr.sessions_dir, sid)
    ctx.attach_event_journal(journal)
    ctx.ensure_epoch(system, [])
    ctx.flush_event_journal()
    mgr.save_index(sid, system_prompt=system,
                   cost_data=components.cost_tracker.to_dict(),
                   message_count=len(messages), count_is_estimate=False)
    journal.close()
    print(f"  [session] 已保存 {sid}（{len(messages)} 条消息事件 + 成本索引）")

    # 列出会话 + 恢复
    sessions = mgr.list_sessions()
    print(f"  [session] 共 {len(sessions)} 个会话")
    loaded = mgr.load_window(components.session.session_id)
    restored_cost = CostTracker.from_dict(
        loaded["cost_data"], pricing=components.cost_tracker.pricing)
    print(f"  [session] 恢复成本：{restored_cost.total.total_tokens} tokens")


# ============================================================
# 4. 成本跟踪 —— CostTracker（按 token 计价，含缓存命中）
# ============================================================
def cost_demo(components: AgentComponents) -> None:
    """成本跟踪：每轮 usage 自动累计，随时可查看摘要与持久化。"""
    for _ln in components.cost_tracker.format_summary().splitlines():
        print(f"  [cost] {_ln}")
    print(f"  [cost] 明细(per_turn): {len(components.cost_tracker.per_turn)} 轮")


# ============================================================
# 5. MCP 扩展 —— 外部工具即插即用（MCP = Tool）
# ============================================================
def mcp_demo(components: AgentComponents) -> None:
    """MCP 服务器接入方式（在 build_agent 调用处显式传入）：

        [[mcp.servers]]
        name = "browser"
        command = ["npx", "-y", "@playwright/mcp@0.0.86"]   # 浏览器自动化 MCP（方便测试）
        cwd = "."
        timeout = 60
        # root/容器专用（仅 root 或容器）：
        # command = ["npx", "-y", "@playwright/mcp@0.0.86",
        #            "--headless", "--isolated", "--no-sandbox"]

    启动后工具自动注册为 mcp__{server}__{tool}，LLM 立即可见。
    """
    print("  [mcp] 将 mcp_servers 显式传给 build_agent 后，")
    print("        build_agent 自动启动并注册工具（如 mcp__fs__read_file）")
    print(f"  [mcp] 当前服务器: "
          f"{components.mcp_manager.list_servers() if components.mcp_manager else '（未启用——未传 mcp_manager_factory）'}")


# ============================================================
# 6. Skill 扩展 —— 技能目录自动发现与注入（缓存安全）
# ============================================================
def skill_demo(components: AgentComponents) -> None:
    """Skill 接入方式（在 build_agent 调用处显式传入）：

        [skills]
        directories = [".skills", "~/.deeparche/skills"]

    build_agent 自动：
    - 扫描目录（frontmatter: name/description）
    - 目录注入用户消息前缀（不污染 system → 缓存安全）
    - 注册 skill() 工具供模型按需加载
    """
    if components.discovered_skills:
        print(f"  [skill] 发现 {len(components.discovered_skills)} 个技能: "
              f"{[s.name for s in components.discovered_skills]}")
    else:
        print("  [skill] 未配置技能目录（显式传入 skills 配置）")


# ============================================================
# 7. FallbackLLM —— 多 provider 故障转移（LLM 层能力）
# ============================================================
from deeparche.llm.adapter import ProtocolAdapter, ThinkingConfig
from deeparche.llm.client import LLMClient
from deeparche.llm.fallback import FallbackLLM


def fallback_demo() -> None:
    """主 provider 宕机时自动切换到备用（chat/stream 接口与 LLMClient 完全一致）。

    场景：主 key 限流 → 备用 key；云端超时 → 本地模型。
    """
    def make_client(base_url: str) -> LLMClient:
        return LLMClient(ProtocolAdapter(
            protocol="compatible", base_url=base_url, api_key="key",
            model="m", thinking=ThinkingConfig(enabled=True)))

    llm = FallbackLLM([make_client("https://primary.example.com/v1"),
                       make_client("https://backup.example.com/v1")])
    # 用 llm 替换 components.loop.llm 即可无缝接入（接口一致）
    print(f"  [fallback] 主备 {len(llm.providers)} 个 provider，自动故障转移")


# ============================================================
# 无 API Key 演示：MockLLM（链路与真实完全一致）
# ============================================================
from deeparche.core.types import StreamEvent as SE


class MockLLM:
    """模拟 LLM：奇数轮调工具，偶数轮收敛。

    2026-08-05：补 complete 方法——LLMProtocol 契约完整实现
    （stream + complete；此前缺 complete——压缩等路径调用会 TypeError——
    本次 Mock 演示未触发属侥幸）。
    """

    def __init__(self):
        self._turn = 0

    def stream(self, messages, tools=None, capabilities=None):
        self._turn += 1
        if self._turn % 2 == 1:
            yield SE(type="reasoning", delta="让我读取项目说明")
            yield SE(type="tool_call", tool_call={
                "id": "c1", "name": "file_read", "arguments": {"path": "README.md"}})
            yield SE(type="done")
        else:
            yield SE(type="text", delta="已读取 README.md 说明。")
            yield SE(type="done", usage=__import__(
                "deeparche.core.types", fromlist=["Usage"]).Usage(
                input_tokens=80, output_tokens=20, cache_read_tokens=60))

    def complete(self, messages, tools=None, capabilities=None):
        """非流式（压缩摘要等场景——LLMProtocol 契约）。"""
        return ("已读取 README.md 说明。", None, None, None, None)


def main() -> None:
    has_key = bool(os.environ.get("API_KEY"))
    print("=" * 60)
    print("DeepArche 编排层示例（5 分钟快速搭建）")
    print("=" * 60)

    # 1. 一键装配（有 Key 用真实 LLM；无 Key 用 Mock 演示全链路）
    components = assemble(api_key=os.environ.get("API_KEY", ""))
    if not has_key:
        components.loop.llm = MockLLM()  # 仅演示：替换 LLM 为模拟实现
    print(f"\n[1] build_agent 装配完成")
    print(f"    模型: {components.adapter.model} | 会话: {components.session.session_id}")
    print(f"    工具: {components.tools.names}")

    # 2. 对话（流式：reasoning/text/tool_call/tool_result/done）
    print("\n[2] 对话（流式事件）")
    final = chat(components, "请读取 README.md 并总结")

    # 3. 会话保存/恢复 + 成本
    print("\n[3] 会话持久化")
    session_demo(components, messages=[
        {"role": "user", "content": "请读取 README.md 并总结"},
        {"role": "assistant", "content": final},
    ])

    # 4. 成本摘要
    print("\n[4] 成本跟踪")
    cost_demo(components)

    # 5-7. 扩展能力演示
    print("\n[5] MCP 扩展")
    mcp_demo(components)
    print("\n[6] Skill 扩展")
    skill_demo(components)
    print("\n[7] FallbackLLM 故障转移")
    fallback_demo()

    print("\n" + "=" * 60)
    print("完成。生产使用：export API_KEY=... 后运行本示例（走真实 LLM）。")
    print("凭证/路径由本示例显式传入；生产请按你的 harness 配置接线。")
    print("=" * 60)


if __name__ == "__main__":
    main()
