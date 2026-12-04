"""渠道宿主运行时组合根：`launch_host(options, registry=...)`。

职责：
- 只以 `ChannelHostOptions` 为输入（CLI 适配层负责 argparse -> options）；
- `ProductRuntime` 是唯一 API host；`ChannelLauncher` 只激活/停止 Display；
- host 主线程是唯一关闭所有者（H2）：`host.wait()` 返回后，在 finally
  依次 `launcher.stop(display)`（内含 Display.stop）、`runtime.close`
  有界等待、`supervisor.uninstall`。

本模块不 import `product.cli`，也不调用 legacy `_do_assemble` /
`ChannelHost.for_loop`。
"""

from __future__ import annotations

import sys
import threading
import time
from typing import Any

from .lifecycle import ChannelHostLifecycle, ChannelInterruptSupervisor
from .options import ChannelHostOptions


def _close_runtime_bounded(runtime: Any, timeout: float = 3.0) -> None:
    """runtime.close() 放 daemon 线程，最多等 timeout 秒；超时不阻塞退出。"""
    done = threading.Event()

    def _close() -> None:
        try:
            runtime.close()
        except Exception as exc:  # noqa: BLE001 —— host 边界可见
            print(f"Warning: runtime.close() 失败: {exc}", file=sys.stderr)
        finally:
            done.set()

    worker = threading.Thread(
        target=_close, name="channel-host-close", daemon=True)
    worker.start()
    if not done.wait(timeout):
        print(f"Warning: runtime.close() 超过 {timeout:.1f}s 未完成；"
              f"进程继续退出（daemon 线程）", file=sys.stderr)


def launch_host(options: ChannelHostOptions, *, registry: Any = None) -> int:
    """按 ChannelRegistry 启动非 CLI 渠道并管理 Display 生命周期。

    Host 主线程是唯一关闭所有者（H2）：`host.wait()` 返回后，在 finally
    依次 `launcher.stop(display)`（内含 Display.stop）、`runtime.close`
    有界等待、`supervisor.uninstall`。
    """
    from deeparche.product.api import ProductRuntime
    from deeparche.product.channels import (
        ChannelLaunchError,
        ChannelLauncher,
        build_channel_registry,
    )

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
    runtime = None
    launcher = None
    display = None
    supervisor = None
    started = time.monotonic()
    try:
        runtime = ProductRuntime(
            work_dir=work_dir,
            provider=options.provider,
            model=options.model,
            sandbox_mode=options.sandbox,
            agent=options.agent,
            load_env=False,
            trust_policy="explicit",
        )
        launcher = ChannelLauncher(runtime, registry)
        display = launcher.activate(
            channel, config={}, approval_presenter=presenter)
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
    except ChannelLaunchError as exc:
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
        if runtime is not None:
            _close_runtime_bounded(runtime)
        if supervisor is not None:
            supervisor.uninstall()
        print(f"[channel-host] stopped reason={host.stop_reason or 'error'} "
              f"elapsed={time.monotonic() - started:.2f}s", flush=True)


__all__ = ["launch_host"]
