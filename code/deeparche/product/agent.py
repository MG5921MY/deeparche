"""DeepArche Agent 门面（生产级同构调用层——教学/嵌入入口）。

设计原则（2026-09-10 Phase 3；B3 2026-09-12 收敛）：
- **同构**：门面 = `product.api.ProductRuntime` 的极简包装——装配/会话/
  回合/成本全在运行时单源（CLI 是另一个消费者；多展示层请直接用
  `ProductRuntime`，见 examples/dev/product/quickstart_headless.py）。
- **分层**：Level 1 教学（构造 + run/stream / 5 行起步）；Level 2 生产嵌入
  （hooks / on_confirm / register_tools / cost / session 续接）；Level 3
  直接使用 ProductRuntime / assemble_session / build_agent 全量面。
- **安全默认**：审批无 on_confirm 回调 → 拒绝（非交互不静默放行）。

教学示例（需 deeparche.toml + API Key）：

    from deeparche import Agent

    agent = Agent(provider="deepseek", model="deepseek-flash")
    print(agent.run("用三句话介绍这个项目的结构"))
    agent.close()
"""

from __future__ import annotations

from typing import Any, Callable, Iterator

__all__ = ["Agent"]


class Agent:
    """生产级同构调用门面（构造即装配；run/stream 即完整回合）。

    与 `product.api.ProductRuntime` 的关系：本类只做参数转发与引用透传——
    行为语义（装配链/回合/落盘/成本/恢复）全部由运行时持有。

    Args:
        provider: 供应商 id（None = 配置默认 provider 或注册表首个）
        model: 模型名（None = 供应商默认；支持 "provider/model" 双段）
        api_key: 显式凭证（None = 读 provider 的 api_key 环境变量）
        work_dir: 工作目录（None = 当前目录；配置/会话/快照均以此锚定）
        session_id: 续接既有会话（None = 新建）
        hooks: AgentHook 列表（观测/注入——可选）
        register_tools: 工具注册回调 (registry) -> None（None = 内置工具全集）
        on_confirm: 审批回调 (tool_name, args_display, risk, system_reason,
            model_reason) -> "approve" | "deny" | "remember"
            （None = 拒绝——安全默认）
        sandbox_mode: 沙箱模式（"auto"/"subprocess"/"passthrough"/"docker"；
            None = 读配置 [sandbox].mode——2026-09-14 修复：默认 None，
            此前默认 "subprocess" 会静默覆盖用户配置）
        llm: 高级覆盖——注入 LLMClient 替身（测试/自定义协议用）
        load_env: 是否加载来源层 .env（默认 True——与 CLI 同源；False 关闭）
    """

    def __init__(self, *, provider: str | None = None, model: str | None = None,
                 api_key: str | None = None, work_dir: str | None = None,
                 session_id: str | None = None, hooks: list | None = None,
                 register_tools: Callable[[Any], None] | None = None,
                 on_confirm: Callable[..., str] | None = None,
                 sandbox_mode: str | None = None,
                 llm: Any = None,
                 load_env: bool = True) -> None:
        from deeparche.product.api.runtime import ProductRuntime

        self._runtime = ProductRuntime(
            provider=provider, model=model, api_key=api_key, work_dir=work_dir,
            session_id=session_id, hooks=hooks, register_tools=register_tools,
            on_confirm=on_confirm, sandbox_mode=sandbox_mode, llm=llm,
            load_env=load_env)

    # ---- 引用透传（既有门面访问面——测试/示例/第三方依赖） --------------

    @property
    def components(self) -> Any:
        return self._runtime.components

    @property
    def loop(self) -> Any:
        return self._runtime.loop

    @property
    def context(self) -> Any:
        return self._runtime.context

    @property
    def session(self) -> Any:
        return self._runtime.session

    @property
    def tools(self) -> Any:
        return self._runtime.tools

    @property
    def cost_tracker(self) -> Any:
        return self._runtime.cost_tracker

    @property
    def session_mgr(self) -> Any:
        return self._runtime.session_mgr

    @property
    def messages_log(self) -> list[dict]:
        return self._runtime.messages_log

    @property
    def session_id(self) -> str:
        """当前会话 id（run/stream 后自动落盘——可交给下次构造续接）。"""
        return self._runtime.session_id

    @property
    def last_content(self) -> str:
        return self._runtime.last_content

    # ---- Level 1/2：公开调用面 ------------------------------------------

    def run(self, task: str) -> str:
        """执行一个完整回合（同步）——返回最终正文。"""
        return self._runtime.run(task).final_content

    def stream(self, task: str) -> Iterator[Any]:
        """执行一个完整回合（流式）——产出 api DisplayEvent 事件流。"""
        yield from self._runtime.stream(task)

    def close(self) -> None:
        """收尾：停 MCP + 落盘会话（幂等——可多次调用）。"""
        self._runtime.close()

    def __enter__(self) -> "Agent":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()
