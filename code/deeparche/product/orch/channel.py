"""渠道契约（Phase 4 2026-10-21）。

- `ChannelPort`：表现层统一接口（CLI / Feishu / 未来 Web 均实现）；
- `ChannelHost`：控制 `ProductRuntime` 生命周期与消息队列；
- `LoopPort`：CLI 任务/流消费所需的最小循环协议（禁止直接 import AgentLoop）。
"""

# Phase 5 收口：本模块仅为 CLI legacy 单源；新渠道走 product.channels。

from __future__ import annotations

from typing import Any, Iterator, Protocol, runtime_checkable


@runtime_checkable
class ChannelPort(Protocol):
    """表现层渠道契约（输入事件流 + 输出事件流 + 审批交互）。"""

    def on_event(self, event: Any) -> None: ...

    def submit_user_input(self, text: str) -> None: ...

    def request_approval(self, request: Any) -> str: ...

    def request_select(self, title: str, options: list[str]) -> str | None: ...

    def close(self) -> None: ...


@runtime_checkable
class InboundChannelPort(Protocol):
    """入站渠道契约（Feishu 等外部渠道显式实现——与出站 ChannelPort 分向）。"""

    def handle_event(self, info: Any) -> Any: ...

    def handle_frame(self, frame: Any) -> Any: ...

    def handle_card_action(self, act: Any) -> Any: ...

    def run_forever(self, *, stop: Any = None, **kw: Any) -> Any: ...

    def close(self) -> None: ...


@runtime_checkable
class LoopPort(Protocol):
    """CLI 侧最小循环协议（只暴露 run_stream；不 import core.loop）。"""

    def run_stream(self, user_input: str,
                   media_parts: list | None = None) -> Iterator[Any]: ...


class ChannelHost:
    """Runtime/循环生命周期统一宿主（CLI/Feishu 共用）。

    - runtime 模式（Feishu/服务面）：`ChannelHost(runtime)`；
    - service 模式（命令面）：`ChannelHost.for_service(service, handle)`——
      命令只走公开 Harness `CommandService`，不触碰运行时私有命令入口；
    - loop 模式（CLI）：`ChannelHost.for_loop(loop)`——CLI 回合驱动统一
      经 `run_stream` 进入，不再直接触碰 `core.loop.AgentLoop`。
    """

    def __init__(self, runtime: Any = None, channel: ChannelPort | None = None,
                 *, loop: Any = None, command_service: Any = None,
                 handle: Any = None) -> None:
        if (command_service is None) != (handle is None):
            raise ValueError("command_service 与 handle 必须同时提供")
        self.runtime = runtime
        self.channel = channel
        self._loop = loop
        self._command_service = command_service
        self._handle = handle

    @classmethod
    def for_loop(cls, loop: Any, channel: ChannelPort | None = None) -> "ChannelHost":
        """CLI 路径：包装已装配循环（零继承、属性经委托透传）。"""
        return cls(runtime=None, channel=channel, loop=loop)

    @classmethod
    def for_service(cls, service: Any, handle: Any,
                    channel: ChannelPort | None = None) -> "ChannelHost":
        """服务面路径：命令经公开 Harness `HarnessService.command` 单源。

        句柄/会话生命周期仍由调用方与 HarnessService 持有；本类只做命令
        执行与 rekey 后新句柄的采用。
        """
        return cls(channel=channel, command_service=service.command,
                   handle=handle)

    def run_stream(self, user_input: str, media_parts: list | None = None):
        """驱动一回合（CLI：委托 loop.run_stream；runtime：委托 stream）。"""
        if self._loop is not None:
            return self._loop.run_stream(user_input, media_parts)
        return self.runtime.stream(user_input)

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        for target in (object.__getattribute__(self, "runtime"),
                       object.__getattribute__(self, "_loop")):
            if target is None:
                continue
            try:
                return object.__getattribute__(target, name)
            except AttributeError:
                continue
        raise AttributeError(name)

    def run(self, text: str, **kwargs: Any) -> Any:
        if self.runtime is None:
            raise RuntimeError("ChannelHost 为 loop 模式——请用 run_stream")
        return self.runtime.run(text, **kwargs)

    def stream(self, text: str, **kwargs: Any) -> Iterator[Any]:
        if self.runtime is None:
            raise RuntimeError("ChannelHost 为 loop 模式——请用 run_stream")
        return self.runtime.stream(text, **kwargs)

    def execute_command(self, line: str, *, emit: Any = None,
                        confirm: Any = None, select: Any = None,
                        render_history: Any = None) -> bool:
        """执行一条命令（只经公开 Harness CommandService；无私有旁路）。

        返回命中/成功语义；命令改变会话时采用返回的新句柄继续后续命令。
        未绑定 Harness 句柄（legacy runtime/loop 模式）⇒ 可见报错，不回退
        到运行时私有命令入口。
        """
        if self._command_service is None or self._handle is None:
            raise RuntimeError(
                "ChannelHost 未绑定 Harness 命令面——"
                "请用 ChannelHost.for_service(service, handle)")
        outcome = self._command_service.execute(
            self._handle, str(line), emit=emit, confirm=confirm,
            select=select, render_history=render_history)
        if outcome.new_handle is not None:
            self._handle = outcome.new_handle
        return bool(outcome.ok)

    def close(self) -> None:
        if self.channel is not None:
            self.channel.close()
        if self.runtime is not None:
            self.runtime.close()
