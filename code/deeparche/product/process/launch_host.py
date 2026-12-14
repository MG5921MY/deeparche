"""产品进程组合根：`launch_host(options, registry=...)`。

职责（E5 / DEC-000126 D4、D6）：

- 只以 `ChannelHostOptions` 为输入（CLI 适配层负责 argparse -> options）；
- process 创建 `HarnessService`（渠道公共面）并取得初始 `SessionHandle`；
  Display 只经 `ChannelContext.harness` / `ChannelContext.session` 使用
  turn/command/event/approval，不直接持有 `ProductRuntime`；
- channel tools 的解析/安装/卸载/回滚归 process（`ChannelRuntimeHost`：
  runtime 构造后安装、停止前卸载、失败回滚关闭）；
- host 主线程是唯一关闭所有者（H2）：`host.wait()` 返回后，在 finally
  依次 `launcher.stop(display)`（内含 Display.stop）、卸载渠道工具、
  `session.close` 有界等待、`supervisor.uninstall`。

本模块属于 `product.process`（上层进程组合），不 import `product.cli`，
也不 import `product.host`（低层运行时宿主只被 `product.harness` 使用），
不调用 legacy `_do_assemble` / `ChannelHost.for_loop`。
"""

from __future__ import annotations

import sys
import time
from typing import Any

from .channel_runtime import ChannelRuntimeHost
from .channel_tools import ChannelToolError
from .lifecycle import ChannelHostLifecycle, ChannelInterruptSupervisor
from .options import ChannelHostOptions


def launch_host(options: ChannelHostOptions, *, registry: Any = None) -> int:
    """按 ChannelRegistry 启动非 CLI 渠道并管理 Display 生命周期。

    Host 主线程是唯一关闭所有者（H2）：`host.wait()` 返回后，在 finally
    依次 `launcher.stop(display)`（内含 Display.stop）、卸载渠道工具、
    `session.close` 有界等待、`supervisor.uninstall`。
    """
    from deeparche.product.channels import (
        ChannelLaunchError,
        ChannelLauncher,
        build_channel_registry,
    )
    from deeparche.product.harness import HarnessService

    work_dir = str(options.work_dir or "")
    channel = str(options.channel or "cli")
    registry = registry or build_channel_registry(work_dir)
    descriptor = registry.get(channel)
    if descriptor is None:
        print(f"Error: 未知渠道 {channel!r}", file=sys.stderr)
        return 2
    if not descriptor.enabled:
        print(f"Error: 渠道已禁用（enabled=false）: {channel!r}",
              file=sys.stderr)
        return 2

    presenter = str(options.approval_presenter or "local").strip().lower()
    if presenter not in ("local", "bus"):
        presenter = "local"

    host = ChannelHostLifecycle()
    runtime_host = None
    harness = None
    handle = None
    launcher = None
    display = None
    supervisor = None
    started = time.monotonic()
    try:
        runtime_host = ChannelRuntimeHost(options, descriptor)
        harness = HarnessService(
            work_dir=work_dir, runtime_factory=runtime_host.create)
        handle = harness.session.create()
        launcher = ChannelLauncher(harness, registry)
        display = launcher.activate(
            channel, config={}, approval_presenter=presenter, session=handle)
        set_host_stop = getattr(display, "set_host_stop", None)
        if callable(set_host_stop):
            set_host_stop(host.request_stop)
        else:
            print(f"Warning: 渠道 {channel!r} 不支持 host stop 请求；"
                  f"仅终端 Ctrl+C 可停止", file=sys.stderr)
        supervisor = ChannelInterruptSupervisor(host, channel)
        supervisor.install()
        host.wait()
        return 0
    except KeyboardInterrupt:
        return 0
    except (ChannelLaunchError, ChannelToolError) as exc:
        print(f"Error: 渠道 {channel!r} 启动失败: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 —— host 边界 fail-visible
        print(f"Error: 渠道 {channel!r} 启动失败: {exc}", file=sys.stderr)
        return 1
    finally:
        host.mark_stopped()
        if display is not None and launcher is not None:
            try:
                launcher.stop(display)
            except Exception:  # noqa: BLE001
                pass
        if runtime_host is not None:
            runtime_host.uninstall()
            runtime_host.close(harness, handle)
        if supervisor is not None:
            supervisor.uninstall()
        print(f"[channel-host] stopped reason={host.stop_reason or 'error'} "
              f"elapsed={time.monotonic() - started:.2f}s", flush=True)


__all__ = ["launch_host"]
