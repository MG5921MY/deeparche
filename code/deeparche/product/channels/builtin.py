"""内置渠道声明（仅 CLI；不启动运行时）。"""

from __future__ import annotations

from .contract import (
    BUILTIN_CLI_NAME,
    BUILTIN_CLI_SOURCE,
    KIND_BUILTIN,
    ChannelCapabilities,
    ChannelDescriptor,
    ChannelSpec,
)


def builtin_cli_channel() -> ChannelDescriptor:
    """内置 CLI 渠道声明（产品预注册——默认开，不靠用户 toml）。"""
    return ChannelDescriptor(
        spec=ChannelSpec(
            name=BUILTIN_CLI_NAME,
            source=BUILTIN_CLI_SOURCE,
            kind=KIND_BUILTIN,
            enabled=True,
            description=("产品内置默认渠道（交互 REPL）——用户输入/业务命令/"
                         "审批/取消经 InputQueue（source=cli）"),
            capabilities=ChannelCapabilities(text=True, image=True,
                                              roles=("controller",)),
        ),
        origin="builtin",
    )


__all__ = ["builtin_cli_channel"]
