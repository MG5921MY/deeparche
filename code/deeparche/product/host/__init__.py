"""产品进程组合根：渠道宿主的选项中立化、生命周期与启动。

- `options.py`：`ChannelHostOptions`（中性输入，不依赖 argparse）；
- `lifecycle.py`：`ChannelHostLifecycle` / `ChannelInterruptSupervisor`；
- `runtime_host.py`：`launch_host(options, registry=...)`。

边界：本包可 import `product.api` / `product.channels`，不 import
`product.cli`；`product.api` / `product.channels` 不 import 本包。
"""

from .lifecycle import ChannelHostLifecycle, ChannelInterruptSupervisor
from .options import ChannelHostOptions
from .runtime_host import launch_host

__all__ = [
    "ChannelHostLifecycle",
    "ChannelHostOptions",
    "ChannelInterruptSupervisor",
    "launch_host",
]
