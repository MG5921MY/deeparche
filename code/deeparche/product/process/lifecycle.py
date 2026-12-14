"""渠道宿主生命周期与终端中断适配（product.process 内部状态机）。

生命周期单一所有者（OUT-000222 / H1–H6）：
- 所有 stop adapter（终端 Ctrl+C、UI shutdown、错误）只调用
  `ChannelHostLifecycle.request_stop(reason)` —— callback 不做重活；
- 只有 host **主线程**执行 `launcher.stop(display)` / `runtime.close()`
  （`launcher.stop` 内含 Display.stop）；
- 第一次 request 优雅停止；第二次 request_force 强制（终端表达）；
- stop 幂等；Display 不拥有 OS handler；
- Windows console mode 是 adapter invariant：安装时设置 + daemon 每秒
  guard，失败只告警一次；诊断行可见。

本模块不创建运行时、不启动渠道。
"""

from __future__ import annotations

import os
import signal
import sys
import threading
from typing import Any

#: 渠道 Ctrl+C handler 引用保活（ctypes 回调/信号 handler 被 GC 会静默失效）。
_CHANNEL_HANDLER_REFS: list[Any] = []


class ChannelHostLifecycle:
    """宿主停止状态机（running -> stopping -> stopped）。

    H3/H4：第一次 `request_stop` 返回 True 并唤醒 `wait()`；后续 request
    返回 False（幂等，不重复触发关闭）；`request_force` 只置位（终端
    supervisor 据此强制退出）。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.state = "running"
        self.stop_reason = ""
        self.stop_requested = threading.Event()
        self.force_requested = threading.Event()

    def request_stop(self, reason: str = "terminal") -> bool:
        with self._lock:
            if self.state != "running":
                return False
            self.state = "stopping"
            self.stop_reason = str(reason or "terminal")
            self.stop_requested.set()
            return True

    def request_force(self) -> None:
        self.force_requested.set()

    def wait(self, timeout: float | None = None) -> bool:
        return self.stop_requested.wait(timeout)

    def mark_stopped(self) -> None:
        with self._lock:
            self.state = "stopped"


class ChannelInterruptSupervisor:
    """把终端中断适配为 host 停止请求（不直接 stop Display）。

    - Windows：`SetConsoleCtrlHandler`；首次 `request_stop("terminal")` 并
      返回 1（已处理），再次 `request_force()` 并返回 0（交给默认强制退出）；
    - POSIX：SIGINT 首次 request_stop；再次恢复默认并重发 SIGINT；
    - console mode guard：daemon 每秒重申 `ENABLE_PROCESSED_INPUT`，失败只
      warning 一次；`uninstall()` 停止 guard 并移除 handler。
    """

    def __init__(self, host: ChannelHostLifecycle, channel_name: str, *,
                 console_guard_interval: float = 1.0) -> None:
        self.host = host
        self.channel_name = channel_name
        self._console_guard_interval = max(
            0.05, float(console_guard_interval))
        self._lock = threading.Lock()
        self._state: dict[str, Any] = {
            "kind": "", "handler": None, "previous": None,
            "console_processed": None,
        }
        self._guard_stop = threading.Event()
        self._guard_thread: threading.Thread | None = None
        self._console_warned = False
        self._terminating = False

    # ---- 安装/卸载 -----------------------------------------------------
    def install(self) -> None:
        try:
            if sys.platform == "win32":
                self._install_windows()
            else:
                self._install_posix()
        except Exception as exc:  # noqa: BLE001 —— 安装失败退回默认中断
            print(f"Warning: 渠道 Ctrl+C 安装失败: {exc}", file=sys.stderr)
        if sys.platform == "win32":
            self._guard_thread = threading.Thread(
                target=self._console_guard, name="channel-console-guard",
                daemon=True)
            self._guard_thread.start()
        self._diagnose_install()

    def uninstall(self) -> None:
        self._guard_stop.set()
        guard = self._guard_thread
        self._guard_thread = None
        if guard is not None and guard is not threading.current_thread():
            guard.join(timeout=1.0)
        handler = self._state.get("handler")
        try:
            if self._state.get("kind") == "win32" and handler is not None:
                import ctypes
                ctypes.windll.kernel32.SetConsoleCtrlHandler(handler, False)
                try:
                    _CHANNEL_HANDLER_REFS.remove(handler)
                except ValueError:
                    pass
            elif self._state.get("kind") == "posix" and handler is not None:
                previous = self._state.get("previous")
                if previous is not None:
                    signal.signal(signal.SIGINT, previous)
        except Exception:  # noqa: BLE001 —— 退出路径不阻断
            pass

    # ---- 平台安装 ------------------------------------------------------
    def _install_windows(self) -> None:
        import ctypes
        self._state["console_processed"] = self._ensure_console_processed()
        ctrl_func = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_ulong)

        def _on_ctrl(ctrl_type: int) -> int:
            return self.handle_ctrl_c(ctrl_type)

        handler = ctrl_func(_on_ctrl)
        _CHANNEL_HANDLER_REFS.append(handler)
        installed = ctypes.windll.kernel32.SetConsoleCtrlHandler(handler, True)
        if not installed:
            _CHANNEL_HANDLER_REFS.remove(handler)
            raise OSError("SetConsoleCtrlHandler 安装失败")
        self._state.update(kind="win32", handler=handler)

    def _install_posix(self) -> None:
        previous = signal.getsignal(signal.SIGINT)

        def _on_sigint(signum, frame) -> None:
            self._handle_sigint(signum, frame)

        signal.signal(signal.SIGINT, _on_sigint)
        self._state.update(kind="posix", handler=_on_sigint,
                           previous=previous)

    # ---- 中断处理（只 request，不做重活） -------------------------------
    def handle_ctrl_c(self, ctrl_type: int = 0) -> int:
        """Windows console handler：1=已处理，0=交给默认（强制退出）。"""
        if ctrl_type != 0:                       # CTRL_C_EVENT
            return 0
        if self.host.request_stop("terminal"):
            print(f"{self.channel_name}: 停止中...（再按 Ctrl+C 强制退出）",
                  flush=True)
            return 1
        self.host.request_force()
        print(f"{self.channel_name}: 强制退出（第二次 Ctrl+C）", flush=True)
        return 0

    def _handle_sigint(self, signum, frame) -> None:
        if self.host.request_stop("terminal"):
            print(f"{self.channel_name}: 停止中...（再按 Ctrl+C 强制退出）",
                  flush=True)
            return
        if self._terminating:                    # 重入保护（极端时序）
            return
        self._terminating = True
        self.host.request_force()
        print(f"{self.channel_name}: 强制退出（第二次 Ctrl+C）", flush=True)
        signal.signal(signal.SIGINT, signal.SIG_DFL)
        os.kill(os.getpid(), signal.SIGINT)

    # ---- console mode guard / 诊断 --------------------------------------
    def _ensure_console_processed(self) -> bool:
        try:
            from deeparche.product.orch.console import set_console_processed
            ok = bool(set_console_processed(True))
        except Exception:  # noqa: BLE001 —— guard 失败不阻断宿主
            ok = False
        if not ok:
            self._warn_console_once()
        return ok

    def _warn_console_once(self) -> None:
        with self._lock:
            if self._console_warned:
                return
            self._console_warned = True
        print("Warning: 控制台 processed 模式设置失败——"
              "Ctrl+C 可能退化为按键输入", file=sys.stderr)

    def _console_guard(self) -> None:
        while not self._guard_stop.wait(self._console_guard_interval):
            self._ensure_console_processed()

    def _diagnose_install(self) -> None:
        kind = self._state.get("kind") or "none"
        if kind == "win32":
            detail = f"console_processed={self._state.get('console_processed')}"
        elif kind == "posix":
            detail = "signal=SIGINT"
        else:
            detail = "fallback=default"
        print(f"[channel-host] interrupt={kind} {detail}", flush=True)


__all__ = [
    "ChannelHostLifecycle",
    "ChannelInterruptSupervisor",
]
