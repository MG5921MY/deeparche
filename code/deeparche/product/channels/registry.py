"""渠道注册/发现（只登记声明；不 import entry、不启动 transport）。"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Sequence

from deeparche.product.manifest import (
    ManifestPack,
    ScanRoot,
    discover_manifests,
)
from deeparche.product.orch.config import user_config_dir

from .builtin import builtin_cli_channel
from .contract import (
    KIND_MANIFEST,
    ChannelCapabilities,
    ChannelDescriptor,
    ChannelSpec,
)


class ChannelRegistry:
    """渠道注册表（只发现/登记/枚举；不 import entry、不启动 transport）。"""

    def __init__(self) -> None:
        self._channels: dict[str, ChannelDescriptor] = {}

    def register(self, channel: ChannelSpec | ChannelDescriptor) -> None:
        """注册渠道声明（同名覆盖——可见告警；不执行 entry）。"""
        descriptor = (channel if isinstance(channel, ChannelDescriptor)
                      else ChannelDescriptor(spec=channel, origin="registered"))
        prior = self._channels.get(descriptor.name)
        if prior is not None:
            print(f"warning: 渠道重复注册——覆盖: {descriptor.name!r}"
                  f"（{prior.kind} → {descriptor.kind}）", file=sys.stderr)
        self._channels[descriptor.name] = descriptor

    def get(self, name: str) -> ChannelDescriptor | None:
        """按名取渠道声明（无 = None）。"""
        return self._channels.get(name)

    def names(self) -> list[str]:
        """渠道名（sorted——稳定）。"""
        return sorted(self._channels)

    def channels(self) -> list[ChannelDescriptor]:
        """渠道声明（按名 sorted）。"""
        return [self._channels[n] for n in self.names()]

    def enabled_channels(self) -> list[ChannelDescriptor]:
        """启用的渠道（按名 sorted）。"""
        return [c for c in self.channels() if c.enabled]

    def sources(self) -> list[str]:
        """渠道 source 标签集合（sorted——与 InputQueue 契约对齐）。"""
        return sorted({c.source for c in self._channels.values()})


def channel_packs_root() -> Path:
    """产品内置渠道包根（`product/channels/packs`——不存在时为空根）。"""
    return Path(__file__).resolve().parent / "packs"


def channel_scan_roots(work_dir: str,
                       extra_dirs: Sequence[str] | None = None
                       ) -> list[ScanRoot]:
    """渠道扫描根（项目 → 显式声明 → 用户级 → 产品内置）。"""
    roots: list[ScanRoot] = []
    current = Path(work_dir).resolve()
    roots.append(ScanRoot(current / ".deeparche" / "channels", "project"))
    for d in extra_dirs or []:
        p = Path(d).expanduser()
        if not p.is_absolute():
            p = current / p
        roots.append(ScanRoot(p, "declared"))
    roots.append(ScanRoot(user_config_dir() / "channels", "user"))
    # 产品内置包优先级最低；manifest 的 ScanRoot 只接受既有来源标签，
    # 渠道 descriptor 的 origin 在 _channel_from_pack 中细化为 product-pack。
    roots.append(ScanRoot(channel_packs_root(), "builtin"))
    return roots


def _channel_from_pack(pack: ManifestPack,
                       *, origin: str = "manifest") -> ChannelDescriptor:
    """清单包 → 渠道声明（只登记，不执行 entry）。"""
    declared_source = pack.section.get("source")
    source = (declared_source.strip() if isinstance(declared_source, str)
              and declared_source.strip() else pack.name)
    raw_tools = pack.section.get("tools")
    if raw_tools is None:
        tools = None
    elif not isinstance(raw_tools, str):
        raise ValueError(
            f"channel.toml [channel].tools 必须是字符串路径: {pack.path}"
            f"（实际: {raw_tools!r}）")
    else:
        tools = raw_tools.strip() or None
    raw_caps = pack.section.get("capabilities")
    caps = raw_caps if isinstance(raw_caps, dict) else {}
    roles = tuple(str(r) for r in (caps.get("roles") or ("controller",)))
    capabilities = ChannelCapabilities(
        text=bool(caps.get("text", True)),
        image=bool(caps.get("image", False)),
        stream=bool(caps.get("stream", False)),
        approval_modal=bool(caps.get("approval_modal", False)),
        queue_edit=bool(caps.get("queue_edit", False)),
        tool_select=bool(caps.get("tool_select", False)),
        session_switch=bool(caps.get("session_switch", False)),
        roles=roles,
        **({"approval_presenters": caps["approval_presenters"]}
           if "approval_presenters" in caps else {}),
    )
    return ChannelDescriptor(
        spec=ChannelSpec(
            name=pack.name,
            source=source,
            kind=KIND_MANIFEST,
            enabled=pack.enabled,
            description=pack.description,
            entry=(pack.entry or None),
            tools=tools,
            capabilities=capabilities,
        ),
        origin=origin,
        path=pack.path,
    )


def _pack_origin(pack: ManifestPack) -> str:
    """渠道包来源：产品内置 packs 标为 product-pack，其余沿用 manifest。"""
    try:
        is_product = (Path(pack.directory).resolve().parent
                      == channel_packs_root().resolve())
    except OSError:
        is_product = False
    return "product-pack" if is_product else "manifest"


def build_channel_registry(work_dir: str,
                           extra_dirs: Sequence[str] | None = None
                           ) -> ChannelRegistry:
    """装配渠道注册表：CLI 内置预注册 + channel.toml 声明（若存在）。"""
    registry = ChannelRegistry()
    registry.register(builtin_cli_channel())
    for pack in discover_manifests("channel",
                                   channel_scan_roots(work_dir, extra_dirs),
                                   on_error="warn"):
        registry.register(_channel_from_pack(pack, origin=_pack_origin(pack)))
    return registry


__all__ = [
    "ChannelRegistry",
    "channel_packs_root",
    "channel_scan_roots",
    "build_channel_registry",
]
