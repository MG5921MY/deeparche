"""process 侧渠道 runtime 初始化注入与工具生命周期（E5）。

设计边界（DEC-000126 D4/D6、DEC-000127 N2）：

- `ChannelRuntimeHost` 是 `launch_host` 交给 `HarnessService` 的唯一
  `runtime_factory`：按 `ChannelHostOptions` 构造 `ProductRuntime`，并在
  构造完成后安装渠道工具（失败 ⇒ 关闭刚构造的 runtime，再可见失败）；
- process 记录本渠道创建的全部 runtime；停止时先卸载工具，再经
  harness `session.close` 收口主会话，剩余 runtime 有界关闭；
- 不复制 session/turn/approval/event 业务：会话、命令、事件、审批全部由
  Display 经 `HarnessService` + `SessionHandle` 使用；
- 不新增第二 runtime/host：runtime 仍由 `HarnessHost` 登记，本类只提供
  构造参数注入与渠道工具装配。
"""

from __future__ import annotations

import sys
import threading
from typing import Any

from .channel_tools import ChannelToolPack
from .options import ChannelHostOptions

_CLOSE_TIMEOUT = 3.0


def _print_warning(message: str) -> None:
    print(f"Warning: {message}", file=sys.stderr)


def _close_runtime_bounded(runtime: Any, timeout: float = _CLOSE_TIMEOUT) -> None:
    """runtime.close() 放 daemon 线程，最多等 timeout 秒；超时不阻塞退出。"""
    done = threading.Event()

    def _close() -> None:
        try:
            runtime.close()
        except Exception as exc:  # noqa: BLE001 —— host 边界可见
            _print_warning(f"runtime.close() 失败: {exc}")
        finally:
            done.set()

    worker = threading.Thread(
        target=_close, name="channel-host-close", daemon=True)
    worker.start()
    if not done.wait(timeout):
        _print_warning(f"runtime.close() 超过 {timeout:.1f}s 未完成；"
                       f"进程继续退出（daemon 线程）")


class ChannelRuntimeHost:
    """渠道 runtime 初始化注入 + 渠道工具安装/卸载/回滚（process 单源）。"""

    def __init__(self, options: ChannelHostOptions, descriptor: Any) -> None:
        self._options = options
        self.tools = ChannelToolPack.resolve(descriptor)
        self._runtimes: list[Any] = []

    # ---- HarnessService runtime_factory ----

    def create(self, ref: Any, *, restore: bool) -> Any:
        """按调用方 open/resume 意图构造 channel runtime（失败回滚关闭）。

        `restore` 由 `HarnessService.session.open/resume` 显式传入：
        `resume=True` 时恢复 checkpoint 产品配置，`open/pending=False`。
        本层只转发，不复制恢复逻辑。
        """
        runtime = self._make_runtime(ref, restore=restore)
        try:
            self.tools.install(runtime)
        except BaseException:
            _close_runtime_bounded(runtime)
            raise
        self._runtimes.append(runtime)
        return runtime

    def _make_runtime(self, ref: Any, *, restore: bool) -> Any:
        from deeparche.product.api import ProductRuntime

        options = self._options
        work_dir = str(getattr(ref, "work_dir", "") or options.work_dir or "")
        kwargs: dict[str, Any] = {
            "work_dir": work_dir,
            "provider": options.provider,
            "model": options.model,
            "sandbox_mode": options.sandbox,
            "agent": options.agent,
            "load_env": False,
            "trust_policy": "explicit",
        }
        session_id = str(getattr(ref, "session_id", "") or "")
        if session_id:
            kwargs["session_id"] = session_id
            # open=False / resume=True 由 harness 传入；渠道不再固定 false。
            kwargs["restore_product_state"] = bool(restore)
        # pending（空 session_id）：只建内存会话，不恢复（默认 False）。
        return ProductRuntime(**kwargs)

    # ---- 停止：先卸载工具，再关闭 runtime ----

    def uninstall(self) -> None:
        """对每个已创建 runtime 卸载渠道工具（best-effort，不冒泡退出路径）。"""
        for runtime in list(self._runtimes):
            try:
                self.tools.uninstall(runtime)
            except Exception as exc:  # noqa: BLE001 —— 退出路径不冒泡
                _print_warning(f"渠道工具卸载失败: {exc}")

    def close(self, service: Any, handle: Any) -> None:
        """关闭本渠道创建的 runtime；主会话句柄经 harness 公共面收口。"""
        main = self._match(handle)
        if main is not None:
            self._runtimes.remove(main)
            self._close_via_harness(service, handle)
        for runtime in list(self._runtimes):
            _close_runtime_bounded(runtime)
        self._runtimes.clear()

    def _match(self, handle: Any) -> Any:
        if handle is None:
            return None
        ref = getattr(handle, "session_ref", None)
        session_id = str(getattr(ref, "session_id", "") or "")
        if not session_id:
            return None
        for runtime in self._runtimes:
            current = getattr(runtime, "session_ref", None)
            if str(getattr(current, "session_id", "") or "") == session_id:
                return runtime
        return None

    def _close_via_harness(self, service: Any, handle: Any) -> None:
        """harness.session.close 有界等待（释放 writer + runtime.close 同源）。"""
        if service is None or handle is None:
            return
        done = threading.Event()

        def _close() -> None:
            try:
                service.session.close(handle)
            except Exception as exc:  # noqa: BLE001 —— host 边界可见
                _print_warning(f"session.close 失败: {exc}")
            finally:
                done.set()

        worker = threading.Thread(
            target=_close, name="channel-host-session-close", daemon=True)
        worker.start()
        if not done.wait(_CLOSE_TIMEOUT):
            _print_warning(
                f"runtime.close() 超过 {_CLOSE_TIMEOUT:.1f}s 未完成；"
                f"进程继续退出（daemon 线程）")


__all__ = ["ChannelRuntimeHost"]
