"""
FallbackLLM——多 LLM 客户端自动故障转移。

设计来源：legacy llm/fallback.py（接口按新内核 LLMClient 适配）

职责：
- 包装多个 LLMClient，按顺序尝试
- 主 provider 失败时自动切换到下一个
- 与 LLMClient 接口兼容（chat / stream），可无缝接入 AgentLoop

缓存安全：LLM 层故障转移不产生任何消息字节变化（无影响）。

使用场景：
- 主 provider 限流/宕机时自动切换备用
- 多 key 轮询降级
- 本地模型 + 云端模型分层

注意事项：
- **建立期失败才切换**：异常，或"首项即 error 事件"（LLMClient 把传输/
  建立异常转为 error 事件——2026-09-16 F1）；业务层错误（如工具结果
  Error）由 AgentLoop 处理，不触发切换
- stream 生成器在第一个 provider 正常产出后不再切换
  （流中途失败按 LLMClient 自身重试逻辑处理）
"""

from __future__ import annotations

from typing import Any, Generator

from deeparche.core.turn_token import (
    TurnCancelled, accepts_cancel_token, iter_with_cancel,
)


class FallbackLLM:
    """多 provider 故障转移客户端。

    使用示例：
        >>> primary = LLMClient(adapter1)
        >>> backup = LLMClient(adapter2)
        >>> llm = FallbackLLM([primary, backup])
        >>> loop = AgentLoop(llm=llm, context=ctx, tools=tools)
    """

    def __init__(self, providers: list[Any]) -> None:
        """初始化。

        Args:
            providers: LLMClient 列表（按优先级排序，第一个为主）

        Raises:
            ValueError: providers 为空
        """
        if not providers:
            raise ValueError("FallbackLLM requires at least one provider")
        self.providers = list(providers)

    @property
    def active_provider(self) -> Any | None:
        """最近一次成功使用的 provider（无则 None）。"""
        return getattr(self, "_active", None)

    def complete(self, messages: list[dict], tools: list[dict] | None = None,
             capabilities: dict | None = None, *, max_tokens: int | None = None,
             cancel_token=None):
        """非流式调用——依次尝试 provider。

        Args:
            messages: 消息列表
            tools: 工具列表
            capabilities: 模型能力（2026-08-05 契约修复——透传）
            cancel_token: 可选取消源；仅前后检查（非流式不可硬中止）——
                取消时不切换下一个 provider。

        Returns:
            LLMClient.complete 的结果 (content, tool_calls, usage, reasoning_content)

        Raises:
            全部 provider 失败时抛出最后一个异常
        """
        if cancel_token is not None:
            cancel_token.raise_if_cancelled()
        last_error = None
        for provider in self.providers:
            if cancel_token is not None:
                cancel_token.raise_if_cancelled()
            try:
                extra = {} if max_tokens is None else {"max_tokens": max_tokens}
                if (cancel_token is not None
                        and accepts_cancel_token(provider.complete)):
                    extra["cancel_token"] = cancel_token
                result = provider.complete(
                    messages, tools=tools, capabilities=capabilities, **extra)
                if cancel_token is not None:
                    cancel_token.raise_if_cancelled()
                self._active = provider
                return result
            except TurnCancelled:
                raise
            except Exception as exc:
                if cancel_token is not None and cancel_token.cancelled:
                    cancel_token.raise_if_cancelled()
                last_error = exc
                continue
        if last_error is not None:
            raise last_error
        raise RuntimeError("FallbackLLM: no provider available")

    def stream(self, messages: list[dict], tools: list[dict] | None = None,
           capabilities: dict | None = None, *,
           no_response_timeout_s: float | None = None,
           cancel_token=None) -> Generator:
        """流式调用——依次尝试 provider。

        建立期失败才切换；流中途异常不切换（由 provider 自身重试处理）。

        建立期判定（2026-09-16 F1 修复）：LLMClient 把传输/建立异常**转为
        error 事件**（不向上抛）——故"首项即 error 事件"等价于建立期失败：
        必须继续下一个 provider（此前把 error 事件当成功绑定 → 故障转移在
        真实失败路径失效）。全部 provider 建立失败时交付**末位** error 事件
        （与无 Fallback 时 LLMClient 事件语义一致——loop 错误路径/回收分类不变）。

        取消（T1）：取消源传递到声明 `cancel_token` 的 provider；未声明的
        provider 由本层取消竞态包装兜底。取消不切换 provider、不交付 error，
        直接停止（上层按取消语义收口）。

        Args:
            messages: 消息列表
            tools: 工具列表
            no_response_timeout_s: 转发给 provider 的 inactivity 阈值
                （侧调用；None = 旧行为）
            cancel_token: 可选取消源（TurnToken/兼容对象）

        Yields:
            StreamEvent 事件流

        Raises:
            全部 provider 调用/迭代直抛失败时抛出最后一个异常
        """
        if cancel_token is not None and cancel_token.cancelled:
            return
        last_error = None
        last_event = None
        extra = {}
        if no_response_timeout_s is not None:
            extra["no_response_timeout_s"] = no_response_timeout_s
        for provider in self.providers:
            if cancel_token is not None and cancel_token.cancelled:
                return
            try:
                provider_extra = dict(extra)
                provider_cancel_aware = False
                if cancel_token is not None:
                    provider_cancel_aware = accepts_cancel_token(provider.stream)
                    if provider_cancel_aware:
                        provider_extra["cancel_token"] = cancel_token
                gen = provider.stream(
                    messages, tools=tools, capabilities=capabilities,
                    **provider_extra)
            except Exception as exc:
                if cancel_token is not None and cancel_token.cancelled:
                    return
                last_error = exc
                continue
            if cancel_token is not None and not provider_cancel_aware:
                gen = iter_with_cancel(
                    gen, cancel_token, thread_name="fallback-stream")
            # 试探第一项：仅"首项产出前"的失败才切换 provider
            # （含空流 StopIteration）。首项已交付后（self._active 已定），
            # 流中途异常向调用方传播——不切换、不重发（与 docstring 承诺
            # 及 LLMClient 自身重试语义一致；此前 yield from 在 try 内被
            # 吞掉 → provider B 从头重发 → 输出重复/拼接错乱 + 请求静默
            # 重执行一次）
            try:
                first = next(gen)
            except StopIteration:
                if cancel_token is not None and cancel_token.cancelled:
                    return
                # provider 无事件产出：尝试下一个
                continue
            except Exception as exc:
                if cancel_token is not None and cancel_token.cancelled:
                    return
                last_error = exc
                continue
            if cancel_token is not None and cancel_token.cancelled:
                close = getattr(gen, "close", None)
                if callable(close):
                    try:
                        close()
                    except Exception:  # noqa: BLE001
                        pass
                return
            if isinstance(first, dict) and first.get("type") == "error":
                # 建立期失败（首项即 error 事件——LLMClient 的建立异常转事件）
                # → 不绑定、尝试下一个；记录末位 error 事件供全失败交付
                last_event = first
                try:
                    gen.close()
                except Exception:
                    pass
                continue
            self._active = provider
            yield first
            yield from gen
            return
        if last_event is not None:
            # 全部 provider 建立失败：交付末位 error 事件（保留原语义——
            # loop 按 error 事件路径处理，含 _classify_llm_exc 回收分类）
            self._active = None
            yield last_event
            return
        if last_error is not None:
            raise last_error
        raise RuntimeError("FallbackLLM: no provider available")
