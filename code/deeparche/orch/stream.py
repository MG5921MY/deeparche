"""
流式消费业务逻辑（2026-08-26——自 api/stream.py 迁入——编排层单源）。

背景：StreamSession 原混合"事件转换 + 回合业务"（context 同步/子代理收口）。
转换是展示契约（api 层）；回合业务是编排语义（orch 层）。拆分后：
- api/stream.py StreamSession：纯转换器（raw StreamEvent → DisplayEvent）——
  结束钩子调用本模块业务函数（api → orch 依赖——方向正确）
- 本模块：回合级业务（内存 context 同步 / 子代理统一收口）——**零展示契约
  依赖**（不 import api——返回值结构化文本——展示事件由 api 转换器包装）

缓存安全：context 同步是过滤后字节回写（内存/落库一致——缓存红线的
一致性来源）——不触碰装配期 system/tools_description。
"""

from __future__ import annotations

import sys
from typing import Any

from deeparche.core.filters import EnvDetailsFilter
from deeparche.core.types import CANCELLED_MARKER, Part


def sync_context_turn(loop: Any, raw_done_content: str | None) -> None:
    """以过滤后的 done content 回写内存 context 最后 assistant turn。

    **契约明示（2026-08-15 四层审计 P3-登记；2026-08-26 迁入 orch）**：
    对 core 状态的"手术式"修改——直接抓 loop.context 并改写最后一轮
    assistant turn 的 text/reasoning 内容（EnvDetailsFilter 过滤后的
    版本——保证内存 context 与落库消息字节一致——缓存红线的
    一致性来源）。第三方展示**依赖此行为**保证内存/落库一致；
    若自行消费 StreamSession，结束迭代后即已同步（无需额外调用）。

    背景（第四轮审计 P2 遗留——env 过滤内存/落库分歧）：落库走
    final_content（过滤后），而 loop 已在内存中用**原始**文本
    add_assistant——resume 重建后历史字节与原会话不一致（前缀缓存
    失效面扩大 + 语义漂移）。done 后以过滤文本重建该轮 text 片段
    （reasoning/tool_call/media 保留；无差异零改动——字节稳定）。

    实现要点：
    - 同步源是 done 原始 content（本轮完整文本）经**独立过滤器**过滤
      ——不能复用 final_content（跨轮累积值——工具循环中间叙述混入
      会导致内存 turn 与轮次语义错位）；
    - 取消轮（CANCELLED_MARKER）不触碰（回合不入库——一致性交给
      finalize_turn）。
    """
    if raw_done_content is None:
        return
    try:
        context = getattr(loop, "context", None)
        turns = getattr(context, "turns", None)
        if not turns or turns[-1].role != "assistant":
            return
    except Exception:
        return
    turn = turns[-1]
    filter2 = EnvDetailsFilter()
    filtered = filter2.feed(raw_done_content) or ""
    filtered += filter2.flush() or ""
    if turn.text == filtered:
        return  # 无过滤差异——零改动（字节稳定）
    # R0/R3：turns 是只读投影，不能改 Turn；append-only 文本修订事件。
    context.set_assistant_text(filtered)


def finish_subagents(mgr: Any, loop: Any, final_content: str) -> list[str]:
    """回合结束统一收口（2026-08-18——空悬根治——2026-08-26 迁入 orch）。

    背景（用户指出）：主 agent 回合异常提前结束 → 子代理空悬、审批/
    会话回传/主 agent 全部丢弃——不合理。会话级统一语义：主 agent
    结束 → 终止所有活跃子代理（经 SubAgentManager——同步/异步全覆盖；
    工具取消仅顺带覆盖同步子代理——跨批次后台子代理只有本收口触达）。

    语义分支：
    - 正常完成（done 非 CANCELLED_MARKER）→ finish_subagents("wait")
      ——等待活跃后台子代理完成回传（对齐 kilo/opencode Effect 完成=
      等待所有 fork）；等待被取消/停滞超时 → 内部转 cancel 终止
      （不空悬）。结果注入 context（user 前缀——缓存红线零影响——
      下轮模型可见）
    - 取消（loop.is_cancelled）/LLM 错误（done=CANCELLED_MARKER）→
      finish_subagents("cancel")——级联 loop.cancel——LLM 流即时中断
    - 异常传播（强制退出/崩溃——GeneratorExit 等）→ 不等待（退出
      清理 _cleanup_subagents 接管）

    2026-08-19 阶段0（用户定稿——结束提醒）：主智能体结束对话——
    调度工具/hook 提醒等待或检查状态——**不得让主智能体结束会话导致
    子智能体空悬**——收口前可见提醒活跃子智能体（默认等待完成——
    用户可中断取消）。

    展示无关（CLI/TUI 共用同一语义）；等待期间 runner.tick 已装配
    （父线程审批弹窗照常——子代理待决审批可交互）。

    Args:
        mgr: SubAgentManager（或 None——无则空操作）
        loop: AgentLoop（取消判定源）
        final_content: 本轮最终正文（CANCELLED_MARKER 判定取消轮）

    Returns:
        提醒文本列表（活跃子智能体可见提示——展示事件由 api 转换器
        包装成 DisplayEvent；无活跃 = 空列表）
    """
    if mgr is None or not hasattr(mgr, "finish_subagents"):
        return []
    reminders: list[str] = []
    _active: list = []
    if hasattr(mgr, "list_active"):
        try:
            _active = list(mgr.list_active() or [])
        except Exception:
            _active = []
    if _active:
        reminders.append(
            f"\n（有 {len(_active)} 个活跃子智能体——回合收口"
            f"：等待完成（默认）——如需终止请中断/取消）")
    # 异常传播路径（强制退出/崩溃）——不阻塞等待——退出清理接管
    if sys.exc_info()[0] is not None:
        return reminders

    def _loop_is_cancelled() -> bool:
        """读取父循环公共取消契约（AgentLoop.is_cancelled / ChannelHost 委托）。

        OUT-000260：旧实现读取 loop 私有取消布尔——AgentLoop 0.45.x 已仅
        保留 TurnToken/is_cancelled；缺失属性时 getattr 默认 False，导致
        finish_subagents("wait") 无法被用户取消中断。此处只消费公共契约，
        不恢复私有兼容属性、不新增第二取消状态。
        """
        value = getattr(loop, "is_cancelled", False)
        return bool(value() if callable(value) else value)

    cancelled = _loop_is_cancelled()
    if cancelled or final_content == CANCELLED_MARKER:
        # 取消/LLM 错误——终止子代理（不空悬——审批/回传不再丢弃）
        mgr.finish_subagents("cancel")
        return reminders
    # 正常完成——等待活跃后台子代理回传（用户取消等待 → 内部转终止）
    results = mgr.finish_subagents(
        "wait",
        cancel_check=_loop_is_cancelled)
    if results:
        context = getattr(loop, "context", None)
        if context is not None and hasattr(context, "inject"):
            context.inject("\n".join(results))
    return reminders
