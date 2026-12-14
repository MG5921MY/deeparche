"""产品进程组合层：渠道宿主的启动、选项、生命周期与中断收口。

- `options.py`：`ChannelHostOptions`（中性输入，不依赖 argparse）；
- `lifecycle.py`：`ChannelHostLifecycle` / `ChannelInterruptSupervisor`；
- `channel_tools.py`：渠道工具 pack 解析/安装/卸载（复用 runtime pack 链）；
- `channel_runtime.py`：runtime 初始化注入 + 渠道工具回滚/关闭；
- `launch_host.py`：`launch_host(options, registry=...)`；
- `config_env.py`：config/env 管理面（work_dir/来源/session 配置/
  bootstrap 目标/`init_config`；复用 orch 单源）；
- `auth.py`：auth 管理面（provider 状态、凭证/TOML 写入事务、回滚、审计；
  DEC-000126 D1——CLI 只负责交互，不进入 harness）。

渠道工具（`channel.toml [channel].tools`）的解析、安装/卸载与回滚归本层
（DEC-000126 D4 / DEC-000127 N2）：`ChannelRuntimeHost` 经 runtime_factory
在 runtime 构造完成后安装、停止前卸载；`product.harness` 只消费已初始化
runtime，不承担 channel tools 构造绑定或 install/uninstall。

边界（DEC-000126 D6）：本包是**上层进程组合**，可依赖
`product.harness` / `product.api` / `product.channels`，不 import
`product.cli`，也不 import `product.host`；低层运行时宿主
（`HarnessHost` / writer lease / generation）留在 `product.host`，
只被 `product.harness` 使用。
"""

from .lifecycle import ChannelHostLifecycle, ChannelInterruptSupervisor
from .launch_host import launch_host
from .options import ChannelHostOptions

__all__ = [
    "ChannelHostLifecycle",
    "ChannelHostOptions",
    "ChannelInterruptSupervisor",
    "launch_host",
]
