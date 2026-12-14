"""渠道工具 pack 生命周期（process 所有——DEC-000126 D4 / DEC-000127 N2）。

职责单源：

- 解析：`ChannelToolPack.resolve(descriptor)` 读取渠道声明的 tools 根
  （`ChannelDescriptor.tools_root`——相对 channel.toml、渠道包内约束）；
- 安装/卸载：委托 runtime 既有 `install_channel_tools` /
  `uninstall_channel_tools`（复用统一 pack 链与引用计数，不新增第二实现）；
- 回滚：由 `ChannelRuntimeHost` 在工厂/Display 启动失败时卸载并关闭 runtime。

`product.harness` 只消费已初始化 runtime，不提供 channel tools 构造绑定；
Display 通过 `ChannelContext` 只拿到 harness 公共面，不接触本模块。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any


class ChannelToolError(RuntimeError):
    """渠道工具声明/装载失败（process 边界可见拒绝）。"""


@dataclass(frozen=True)
class ChannelToolPack:
    """已解析的渠道工具 pack（root=None 表示渠道无 tools 声明）。"""

    channel: str
    root: Path | None = None

    @property
    def declared(self) -> bool:
        return self.root is not None

    @classmethod
    def resolve(cls, descriptor: Any) -> "ChannelToolPack":
        """从渠道声明解析工具根（非法声明 fail-visible）。"""
        channel = str(getattr(descriptor, "name", "") or "")
        if not getattr(descriptor, "tools", None):
            return cls(channel=channel)
        try:
            root = descriptor.tools_root
        except ValueError as exc:
            raise ChannelToolError(
                f"渠道 {channel!r} tools 配置非法: {exc}") from exc
        if root is None:
            raise ChannelToolError(f"渠道 {channel!r} 声明了 tools 但没有根")
        return cls(channel=channel, root=Path(root))

    def install(self, runtime: Any, config: dict | None = None) -> list[str]:
        """装载到已构造 runtime（失败 ⇒ ChannelToolError，由调用方回滚）。

        `config=None` ⇒ 使用 runtime 已加载的根 `[tools]`（`ProductRuntime`
        单源解析，渠道 pack 只拿自身 scoped 视图）；显式 dict（含 `{}`）
        完全接管，不合并根 `[tools]`。
        """
        if self.root is None:
            return []
        try:
            return list(runtime.install_channel_tools(
                self.channel, self.root, config))
        except Exception as exc:  # noqa: BLE001 —— process 边界包装
            raise ChannelToolError(
                f"渠道 {self.channel!r} 工具装载失败: "
                f"{type(exc).__name__}: {exc}") from exc

    def uninstall(self, runtime: Any) -> None:
        """从 runtime 卸载本渠道工具（引用归零后由 runtime 单源清理）。"""
        if self.root is None:
            return
        runtime.uninstall_channel_tools(self.channel)


__all__ = ["ChannelToolError", "ChannelToolPack"]
