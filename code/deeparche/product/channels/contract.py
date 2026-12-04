"""渠道契约（扩展层；不依赖 product.orch 业务）。

包含渠道声明、地址、转换协议、能力声明与能力矩阵单源。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

# 渠道种类（kind 扩展位——清单文件名 = kind；"channel" = channel.toml）
KIND_BUILTIN = "builtin-channel"
KIND_MANIFEST = "manifest"

# 内置 CLI 渠道（source 单源：CLI 入队标签）
BUILTIN_CLI_NAME = "cli"
BUILTIN_CLI_SOURCE = "cli"

#: 渠道能承载的展示方（auto 是宿主策略，不是渠道能力）。
APPROVAL_PRESENTERS = ("local", "bus")


@dataclass(frozen=True)
class ChannelCapabilities:
    """渠道展示/交互能力声明（扩展契约；不是业务权限）。"""

    text: bool = True
    image: bool = False
    stream: bool = False
    approval_modal: bool = False
    queue_edit: bool = False
    tool_select: bool = False
    session_switch: bool = False
    roles: tuple[str, ...] = ("controller",)
    #: 渠道能承载的**展示方**（local/bus）；auto 是宿主策略，不是渠道能力。
    approval_presenters: tuple[str, ...] = ("local", "bus")

    def __post_init__(self) -> None:
        # TOML 读入为 list；契约面统一 tuple，并拒绝未知/空声明。
        presenters = self.approval_presenters
        if not isinstance(presenters, tuple):
            presenters = tuple(presenters or ())
        normalized = tuple(str(p).strip().lower() for p in presenters)
        unknown = [p for p in normalized if p not in APPROVAL_PRESENTERS]
        if unknown:
            raise ValueError(
                f"未知渠道 approval_presenters: {unknown!r}——"
                f"可选：{' / '.join(APPROVAL_PRESENTERS)}")
        if not normalized:
            raise ValueError("approval_presenters 不能为空——至少声明 local 或 bus")
        object.__setattr__(self, "approval_presenters", normalized)


@dataclass(frozen=True)
class ChannelSpec:
    """渠道声明（发现阶段只解析此对象，不 import entry/不启动）。"""

    name: str
    source: str
    kind: str = KIND_BUILTIN
    enabled: bool = True
    description: str = ""
    entry: str | None = None
    #: 渠道工具 pack 根（相对 channel.toml 目录；None = 无渠道工具）。
    tools: str | None = None
    capabilities: ChannelCapabilities = ChannelCapabilities()
    start_hint: str = ""


@dataclass(frozen=True)
class ChannelDescriptor:
    """已发现的渠道声明 + 来源元数据（Registry 的登记对象）。"""

    spec: ChannelSpec
    origin: str = "builtin"
    path: Path | None = None

    @property
    def name(self) -> str:
        return self.spec.name

    @property
    def source(self) -> str:
        return self.spec.source

    @property
    def kind(self) -> str:
        return self.spec.kind

    @property
    def enabled(self) -> bool:
        return self.spec.enabled

    @property
    def description(self) -> str:
        return self.spec.description

    @property
    def entry(self) -> str | None:
        return self.spec.entry

    @property
    def tools(self) -> str | None:
        """渠道工具 pack 根声明（相对 channel.toml；None = 无渠道工具）。"""
        return self.spec.tools

    @property
    def tools_root(self) -> Path | None:
        """解析后的渠道工具 pack 根（只允许 channel 包内相对路径）。"""
        raw = self.spec.tools
        if not raw:
            return None
        if self.path is None:
            raise ValueError(
                f"渠道 {self.name!r} 声明了 tools 但缺少 channel.toml 路径")
        base = Path(self.path).resolve().parent
        declared = Path(raw)
        if declared.is_absolute():
            raise ValueError(
                f"渠道 {self.name!r} 的 tools 必须是相对 channel.toml 的路径"
                f"（实际: {raw!r}）")
        root = (base / declared).resolve()
        try:
            root.relative_to(base)
        except ValueError as exc:
            raise ValueError(
                f"渠道 {self.name!r} 的 tools 越界（必须位于渠道包内）: "
                f"{raw!r}") from exc
        if not root.is_dir():
            raise ValueError(
                f"渠道 {self.name!r} 的 tools 目录不存在: {root}")
        return root

    @property
    def capabilities(self) -> ChannelCapabilities:
        return self.spec.capabilities

    @property
    def start_hint(self) -> str:
        return self.spec.start_hint


# 地址形态（ChannelAddress.kind——与 source 正交）
ADDRESS_DM = "dm"
ADDRESS_CHANNEL = "channel"
ADDRESS_WEBHOOK = "webhook"
ADDRESS_CONSOLE = "console"
ADDRESS_WEBUI = "webui"

ADDRESS_KINDS = (ADDRESS_DM, ADDRESS_CHANNEL, ADDRESS_WEBHOOK,
                 ADDRESS_CONSOLE, ADDRESS_WEBUI)


@dataclass(frozen=True)
class ChannelAddress:
    """统一寻址（S6 最小契约）——native 事件 → 回复地址单源。"""

    kind: str
    id: str
    extra: dict | None = None

    def to_handle(self) -> str:
        """稳定句柄（`<kind>:<id>`——extra 不入句柄）。"""
        return f"{self.kind}:{self.id}"

    def to_dict(self) -> dict:
        """序列化（kind/id 必在；extra 非空才带——稳定形状）。"""
        out: dict = {"kind": self.kind, "id": self.id}
        if self.extra:
            out["extra"] = dict(self.extra)
        return out

    @classmethod
    def from_dict(cls, data: dict) -> "ChannelAddress":
        """反序列化（缺字段按空串——调用方校验；不抛错=宽容读）。"""
        extra = data.get("extra")
        return cls(kind=str(data.get("kind") or ""),
                   id=str(data.get("id") or ""),
                   extra=dict(extra) if isinstance(extra, dict) else None)


def parse_handle(handle: str) -> ChannelAddress:
    """句柄 → 地址（非法 → ValueError）。"""
    kind, sep, rest = str(handle or "").partition(":")
    if not sep or not kind or not rest:
        raise ValueError(f"非法渠道句柄: {handle!r}（应形如 <kind>:<id>）")
    return ChannelAddress(kind=kind, id=rest)


class ChannelConverter(Protocol):
    """渠道转换协议（native ↔ 内核；实现=各渠道入站适配器）。"""

    def address_from_native(self, native: object) -> ChannelAddress | None:
        ...

    def payload_from_native(self, native: object) -> dict | None:
        ...


# ---- 能力矩阵（S6——常量单源）--------------------------------------
CAPABILITY_CARD_FULL = "full"
CAPABILITY_CARD_NONE = "none"
QUEUE_INPUT_QUEUE = "InputQueue（单会话 FIFO——唯一业务入口）"


@dataclass(frozen=True)
class ChannelCapability:
    """渠道能力矩阵条目（`render_capability_matrix_md()` 渲染）。"""

    key: str
    source: str
    text: bool
    image: bool
    card: str
    timeout: str
    note: str = ""
    queue: str = QUEUE_INPUT_QUEUE


CHANNEL_CAPABILITIES: tuple[ChannelCapability, ...] = (
    ChannelCapability(
        key="cli", source=BUILTIN_CLI_SOURCE, text=True, image=True,
        card=CAPABILITY_CARD_NONE,
        timeout="无限等（进程内——无超时语义）",
        note="交互 REPL；确认=终端按键；source 单源=BUILTIN_CLI_SOURCE"),
)

_CARD_LABELS = {CAPABILITY_CARD_FULL: "✅ full",
                CAPABILITY_CARD_NONE: "—"}


def render_capability_matrix_md() -> str:
    """能力矩阵 → Markdown 表（文档块与常量单源）。"""
    lines = [
        "| 渠道 | source | text | image | card | 超时 | 队列 |",
        "|------|--------|------|-------|------|------|------|",
    ]
    for c in CHANNEL_CAPABILITIES:
        lines.append(
            f"| {c.key} | `{c.source}` | {'✅' if c.text else '—'} | "
            f"{'✅' if c.image else '—'} | {_CARD_LABELS.get(c.card, c.card)} | "
            f"{c.timeout} | {c.queue} |")
    return "\n".join(lines)


__all__ = [
    "KIND_BUILTIN", "KIND_MANIFEST",
    "BUILTIN_CLI_NAME", "BUILTIN_CLI_SOURCE",
    "APPROVAL_PRESENTERS",
    "ChannelCapabilities", "ChannelSpec", "ChannelDescriptor",
    "ADDRESS_DM", "ADDRESS_CHANNEL", "ADDRESS_WEBHOOK",
    "ADDRESS_CONSOLE", "ADDRESS_WEBUI", "ADDRESS_KINDS",
    "ChannelAddress", "parse_handle", "ChannelConverter",
    "CAPABILITY_CARD_FULL", "CAPABILITY_CARD_NONE",
    "QUEUE_INPUT_QUEUE", "ChannelCapability", "CHANNEL_CAPABILITIES",
    "render_capability_matrix_md",
]
