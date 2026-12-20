"""
内核级快速搭建示例 —— 5 分钟搭一个 AgentLoop（不用编排层）

适用场景：
- 你需要完全控制每个组件（教学 / 测试 / 研究）
- 你不想要任何额外抽象，只用三件套：
      Context Manager（这次 LLM 调用该看什么）
      Tool Registry  （LLM 能调用哪些外部能力）
      Agent Loop     （下一步做什么、何时停）

与 quickstart_orchestrator.py 的区别：
- 本示例：直接使用 core 层，逐步组装，每个组件都可替换
- 编排示例：build_agent() 一行装配全部，适合快速落地

core-only 完整小应用（真实模型接入 + 自定义工具 + trace）见
quickstart_core_kb.py——本示例偏"组件逐个讲"，那个偏"一条可复制的闭环"。

运行方式：
    python code/deeparche/examples/dev/platform/quickstart_kernel.py
    （无 API Key 时自动用 MockLLM 演示完整链路；有 API_KEY 环境变量时走真实 LLM）

学习路径：按 1→8 顺序阅读，每个小节讲解一个内核组件。
"""

# 运行前提：uv sync（项目根）——脚本直接使用已安装的 deeparche 包
import os
import sys
import tempfile
import time
from pathlib import Path

try:
    sys.stdout.reconfigure(errors="replace")
    sys.stderr.reconfigure(errors="replace")
except (AttributeError, ValueError):
    pass


# ============================================================
# 1. LLM 客户端 —— 唯一的"外部"依赖，其余全部是内核
# ============================================================
from deeparche.llm.adapter import ProtocolAdapter, ThinkingConfig
from deeparche.llm.client import LLMClient


def make_llm() -> LLMClient:
    """创建 LLM 客户端。

    三协议可选（ProtocolAdapter 自动切换）：
        compatible   → OpenAI 兼容端点（DeepSeek / MiMo / 任意兼容网关）
        responses    → OpenAI Responses API
        claude       → Anthropic Messages API
    """
    adapter = ProtocolAdapter(
        protocol=os.environ.get("PROTOCOL", "compatible"),
        base_url=os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1"),
        api_key=os.environ.get("API_KEY", ""),
        model=os.environ.get("MODEL", "mimo-v2.5-pro"),
        thinking=ThinkingConfig(enabled=True),  # 推理内容（reasoning）单独流式输出
        max_output_tokens=4096,
    )
    return LLMClient(adapter)


# ============================================================
# 2. 工具注册 —— 能力扩展：Tool = name + schema + fn
# ============================================================
from deeparche.core.tools import ToolRegistry


def make_tools() -> ToolRegistry:
    """创建工具注册表。两种注册方式：

    方式 A：装饰器（代码内定义工具，最常用）
    方式 B：registry.add()（程序化注册，如 MCP/Skill 工具）
    """
    registry = ToolRegistry()

    # ── 方式 A：装饰器注册（省略 parameters → 自动推断 schema）────────
    # 理论原则 4 的落地：infer_schema(fn) 从类型注解自动生成 JSON Schema，
    # 参数描述来自 docstring 的 Args 段——无需手写 JSON。
    @registry.register(
        name="add",
        description="Add two numbers and return the sum.",  # 描述要写清楚，LLM 靠它选工具
        read_only=True,   # 元数据：只读操作（用于安全策略/展示）
        risk_level="low",
    )
    def add(a: float, b: float) -> str:
        """两个数相加。

        参数:
            a: 第一个数
            b: 第二个数
        """
        return f"{a} + {b} = {a + b}"

    # ── 方式 B：程序化注册（函数已存在于其他模块时）──────────
    registry.add(
        name="get_time",
        description="Return the current date and time (ISO format).",
        parameters={"type": "object", "properties": {}},
        fn=lambda: f"Now: 2026-07-31 18:30",  # 实际可用 datetime.now()，这里保持示例确定性
        read_only=True,
    )

    # ── 内置文件工具（记忆 = md 文件，模型用它维护）──────────
    from deeparche.builtin.file_tools import register_file_tools
    register_file_tools(registry, ".")

    return registry


# ============================================================
# 3. 上下文管理 —— 缓存友好组装器（内核第一等公民）
# ============================================================
from deeparche.core.context import ContextManager


def make_context() -> ContextManager:
    """创建上下文管理器。

    缓存友好设计（本框架核心价值）：
    - system 消息会话内字节级固定 → 服务端前缀缓存永远命中
    - 动态内容走"注入"（用户消息前缀），不污染 system

    注入两种方式：
        inject(text)            → 一次性（下次消息后消费）
        inject_persistent(text) → 持续状态（每轮都在；只放短摘要/锚点，
                                  完整内容写文档、注入路径）
    """
    system = (
        "You are a helpful assistant. "
        "Use tools when needed, and always answer in Chinese."
    )
    ctx = ContextManager(system_message=system)

    # 演示注入（一次性）：会话内某轮临时规则
    ctx.inject("（临时提示：用户正在调试代码，回答请给出可复制的命令）")
    return ctx


# ============================================================
# 4. 安全决策 —— 最小语义（2026-08-26 最终精简——evaluate 纯函数 +
# 审批开关——未命中策略在编排/调用方）
# ============================================================
from deeparche.core.permission import Resource, Rule, evaluate


def make_checker(require_approval: bool = False):
    """创建安全决策回调（编排层——规则 + 未命中策略）。

    规则匹配（evaluate——白名单 allow / 黑名单 deny）→ 命中 allow/deny；
    未命中 → require_approval ? ask : allow（审批开关——最小语义默认关）。

    Returns:
        checker(tool_name, resources) -> (decision, reason)
    """
    rules = [
        Rule("shell_*", Resource("cmd", "rm -rf*"), "deny"),   # 黑名单
        # 白名单（文件工具五个动作逐条显式——不做族名通配）
        Rule("read", Resource("fs", "**"), "allow"),
        Rule("write", Resource("fs", "**"), "allow"),
        Rule("edit", Resource("fs", "**"), "allow"),
        Rule("grep", Resource("fs", "**"), "allow"),
        Rule("glob", Resource("fs", "**"), "allow"),
    ]

    def checker(action: str, resources: list[Resource]) -> tuple[str, str]:
        d = evaluate(action, resources, rules=rules)
        if d is not None:
            return d, ("规则拒绝" if d == "deny" else "规则允许")
        return ("ask" if require_approval else "allow"), \
               ("需要审批" if require_approval else "默认放行")

    return checker


# ============================================================
# 5. 钩子 —— 可观测性 + 控制流（不侵入内核）
# ============================================================
from deeparche.core.hooks import AgentHook, HookContext


class LoggingHook(AgentHook):
    """钩子示例：记录每次 LLM 调用与工具执行。

    钩子可以做的事：
    - before_llm_call：改写消息、跳过调用（SkipLLMCall）、中止（HookAbortRun）
    - before_tool_call：改写参数、跳过工具（SkipToolExecution）
    - after_tool_call：改写结果
    - on_llm_error / on_tool_error：错误降级
    """

    def before_llm_call(self, ctx: HookContext, messages: list[dict]):
        print(f"  [hook] → LLM 调用，消息数 {len(messages)}")
        return None  # None = 不修改

    def before_tool_call(self, ctx: HookContext, tool_name: str, arguments: dict):
        print(f"  [hook] → 工具 {tool_name}({arguments})")
        return None


# ============================================================
# 6. 记忆 —— 文件式（两级目录，模型用现有文件工具读写）
# ============================================================
def make_memory_dir(root: str | None = None) -> str:
    """准备记忆目录（显式根目录——平台示例零约定）。

    两级结构：
    - project/          项目全局记忆：跨会话稳定的项目事实与约定
    - timeline/YYYY-MM-DD/  时间流记忆：当日工作记录，按日期检索

    模型用现有工具维护：write 创建、edit 更新、
    read 读取、shell ls 列出；变更时收到轻量提醒（内容不注入）。

    Args:
        root: 记忆根目录。缺省 = 临时目录（示例安全默认：不触碰任何
            `.deeparche` 约定）；生产把需要持久化的目录显式传入即可。
    """
    mem_dir = Path(root) if root else Path(
        tempfile.mkdtemp(prefix="kernel_memory_"))
    project_dir = mem_dir / "project"
    today_dir = mem_dir / "timeline" / time.strftime("%Y-%m-%d")
    project_dir.mkdir(parents=True, exist_ok=True)
    today_dir.mkdir(parents=True, exist_ok=True)

    prefs = project_dir / "preferences.md"
    if not prefs.exists():
        prefs.write_text(
            "# 用户偏好\n\n<!-- 项目全局记忆：模型用 edit/read 维护 -->\n\n"
            "- 回答使用简体中文\n",
            encoding="utf-8")
    return str(mem_dir)


# ============================================================
# 7. 压缩 —— 上下文宽度优化（阈值触发，非每轮执行）
# ============================================================
from deeparche.core.compaction import CompactionPolicy


def make_compaction(llm: LLMClient) -> CompactionPolicy:
    """创建压缩策略。

    触发级别（参考 Reasonix）：
    - soft 50%：仅通知
    - hard 80%：分区折叠 + LLM 摘要（失败回退机械折叠）
    - force 90%：强制压缩
    """
    return CompactionPolicy(
        max_tokens=100000,   # 上下文窗口（0=自动按 max_output_tokens*8 估算）
        tail_tokens=16384,   # 尾部保留预算（min(配置, 窗口*0.5)）
        llm_client=llm,      # 提供后启用 LLM 摘要；None 则只做机械折叠
    )


# ============================================================
# 8. 主循环 —— 组装全部，跑起来（核心只此一步）
# ============================================================
from deeparche.core.loop import AgentLoop
from deeparche.core.types import StreamEvent


def build_harness(llm, tools, context, checker, hooks, compaction, loop_messages=None) -> AgentLoop:
    """把 1-7 的组件组装成 Agent（理论：Agent = Harness + LLM）。

    AgentLoop 已内置的能力：
    - Think→Act→Observe 循环、max_turns 上限、并行工具执行（max_parallel_tools）
    - 每轮前自动压缩（传入 compaction 即启用）
    - Doom loop 防护（连续相同工具调用 3 次警告 / 5 次强制停止）
    - confirm 审批（safety 返回 confirm 时发出 confirm_request 事件）
    - 反馈消息可配置（messages 参数覆盖默认，见 DEFAULT_LOOP_MESSAGES）
    记忆不在此传入——记忆 = 目录（本例显式传入临时目录：project/ + timeline/日期/），
    模型用现有文件工具（read/edit/shell）主动读写（零注入、零缓存影响）。
    """
    return AgentLoop(
        llm=llm,
        context=context,
        tools=tools,
        max_turns=10,
        hooks=hooks,
        safety_checker=checker,
        compaction=compaction,  # 压缩自动触发
        messages=loop_messages,  # 自定义反馈消息（None = 默认）
    )


def consume_stream(loop: AgentLoop, user_input: str) -> None:
    """消费流式事件——展示 loop 产生的全部事件类型。

    事件类型：reasoning（推理）/ text（正文）/ tool_call / tool_result /
              confirm_request（需确认）/ error / done（含 usage）
    """
    print(f"\n>>> {user_input}\n")
    for event in loop.run_stream(user_input):
        if event.type == "reasoning":
            print(f"  🤔 {event.delta}", end="", flush=True)
        elif event.type == "text":
            print(f"{event.delta}", end="", flush=True)
        elif event.type == "tool_call":
            print(f"\n  🔧 {event.tool_name}({event.tool_arguments})")
        elif event.type == "tool_result":
            print(f"  ↩️  {event.tool_result[:80]}")
        elif event.type == "confirm_request":
            # 真实场景：询问用户；这里演示直接拒绝
            print(f"  🛂 需要确认: {event.tool_name} —— 演示拒绝")
            loop.resolve_confirm("deny")
        elif event.type == "done":
            if event.usage:
                print(f"\n  [usage] in={event.usage.input_tokens} out={event.usage.output_tokens}")
            print("  [done]")


# ============================================================
# 无 API Key 的演示：MockLLM 展示完整事件链路
# ============================================================
from deeparche.core.types import StreamEvent as SE  # 与内核同一事件类


class MockLLM:
    """模拟 LLM：奇数轮调用工具（演示工具/记忆/安全），偶数轮收敛回答。

    事件类型与真实 LLMClient 保持一致：推理内容产 "reasoning"，
    AgentLoop 统一转发为对外事件 "reasoning"。
    """

    def __init__(self, memory_dir: str):
        self._turn = 0
        self._prefs = str(Path(memory_dir) / "project" / "preferences.md")

    def stream(self, messages, tools=None, capabilities=None):
        self._turn += 1
        if self._turn == 1:
            # 演示记忆维护：模型用 edit 写入记忆文件（人类可读 md）
            yield SE(type="reasoning", delta="用户偏好应写入记忆文件")
            yield SE(type="tool_call", tool_call={
                "id": "c1", "name": "edit",
                "arguments": {"path": self._prefs,
                              "old_string": "- 回答使用简体中文",
                              "new_string": "- 回答使用简体中文\n- 用户偏好：简洁的回答"}})
            yield SE(type="done")
        elif self._turn == 2:
            # 演示记忆读取：回答前读记忆文件（模型自己用关键词/文件工具）
            yield SE(type="reasoning", delta="读取记忆文件")
            yield SE(type="tool_call", tool_call={
                "id": "c2", "name": "read", "arguments": {"path": self._prefs}})
            yield SE(type="done")
        elif self._turn == 3:
            # 用计算工具
            yield SE(type="tool_call", tool_call={
                "id": "c3", "name": "add", "arguments": {"a": 1, "b": 2}})
            yield SE(type="done")
        else:
            yield SE(type="reasoning", delta="基于记忆文件与工具结果回答")
            yield SE(type="text", delta="1 + 2 = 3（已按记忆文件的偏好简洁回答）。")
            yield SE(type="done", usage=__import__(
                "deeparche.core.types", fromlist=["Usage"]).Usage(
                input_tokens=80, output_tokens=15, cache_read_tokens=60))


def main() -> None:
    # 有真实 Key → 真实 LLM；否则 → Mock 演示（链路完全一致）
    memory_dir = make_memory_dir()  # 显式临时目录（平台示例零 .deeparche 约定）
    llm = make_llm() if os.environ.get("API_KEY") else MockLLM(memory_dir)
    tools = make_tools()
    context = make_context()
    checker = make_checker(require_approval=False)
    hooks = [LoggingHook()]
    compaction = make_compaction(llm) if os.environ.get("API_KEY") else CompactionPolicy(max_tokens=100000, tail_tokens=16384)

    # 提示词可配置：自定义 loop 反馈消息（默认见 DEFAULT_LOOP_MESSAGES）
    custom_messages = {
        "max_turns_reached": "已达最大轮次 {max_turns}",
    }
    loop = build_harness(llm, tools, context, checker, hooks, compaction,
                         loop_messages=custom_messages)

    # 运行（流式消费演示全部事件：记忆写入 → 记忆读取 → 计算 → 收敛）
    consume_stream(loop, "帮我计算 1+2（先记住我的偏好）")

    # 记忆文件（人类可读；本示例为临时目录——持久化由调用方显式指定根）
    print("\n--- 记忆目录（人类可读，两级结构） ---")
    print((Path(memory_dir) / "project" / "preferences.md")
          .read_text(encoding="utf-8").strip())

    # 简单调用方式：run() 直接返回最终文本
    print("\n--- run() 简单调用 ---")
    print(loop.run("再算 100+200"))

    # ============================================================
    # 多 Agent 编排（产品层——见 product/quickstart_subagent.py）
    # 子代理装配属于产品层约定；平台组保持 core/llm/orch/builtin 零约定，
    # 不在本示例展开。
    # ============================================================
    print("\n--- 多 Agent 编排：见 dev/product/quickstart_subagent.py ---")


if __name__ == "__main__":
    main()
