"""渠道宿主启动选项（product.process 中性值对象——不依赖 argparse/CLI 命名空间）。

组合根只认这里的值：provider/model/sandbox/agent/channel/
approval_presenter 与工作目录；CLI 适配层负责把 argparse 转成本对象。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ChannelHostOptions:
    """一次渠道宿主启动的完整输入（值对象——无 CLI 语义）。"""

    work_dir: str
    channel: str = "cli"
    provider: str | None = None
    model: str | None = None
    sandbox: str | None = None
    agent: str | None = None
    approval_presenter: str | None = None


__all__ = ["ChannelHostOptions"]
