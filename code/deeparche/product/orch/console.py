"""终端控制台卫生（产品级共享——终端入口单源：CLI 主入口 / 桌面/服务型入口）。

R1 修复（2026-09-25，根因定位-网页启动）：
服务型入口（当时是 `deeparche web`，2026-10-01 随 webui 展示层归档而摘除）
曾**跳过**控制台模式复位——若上次进程非正常退出遗留 raw
模式（ENABLE_PROCESSED_INPUT 关闭），Ctrl+C 不再产生 SIGINT，表现为
「无法打断 / 终端锁死」。本模块供所有终端入口在**任何输入 / 服务启动前**调用。

- reset_console_mode()：恢复行编辑三件套（PROCESSED|LINE|ECHO——保留 VT 标志）
- set_console_processed(enable)：执行窗口内切换 ENABLE_PROCESSED_INPUT
  （幂等、失败静默；返回是否切换成功）

平台：win32 专属；非 win32 为 no-op/False；无控制台（管道/重定向）安全。
（2026-09-25 自 product/cli/input_stack.py 迁入——服务入口需同一实现，
禁止两套。）
"""

from __future__ import annotations

import sys


def reset_console_mode() -> None:
    """启动时重置控制台模式（2026-08-16 孤儿 raw 模式修复；R1 2026-09-25 扩到服务入口）。

    背景：prompt_toolkit 会话以 raw 模式运行（ENABLE_PROCESSED_INPUT /
    ENABLE_LINE_INPUT 关闭）；若上次进程**非正常退出**（第二按 Ctrl+C
    强制终止——finally 未执行），控制台遗留 raw 模式——下次启动任何
    程序（含服务型入口、--auth 向导）都继承：Ctrl+C 回显为 ^C
    不中断、无行编辑（"交互似乎有问题"）。本函数在任何输入前恢复标准
    行编辑模式（保留 VT 处理标志——不影响 ANSI）。
    """
    if sys.platform != "win32":
        return
    try:
        import ctypes
        k32 = ctypes.windll.kernel32
        handle = k32.GetStdHandle(-10)  # STD_INPUT_HANDLE
        mode = ctypes.c_ulong()
        if not k32.GetConsoleMode(handle, ctypes.byref(mode)):
            return
        # 恢复行编辑三件套 + 保留 VT 标志
        sane = mode.value | 0x0001 | 0x0002 | 0x0004  # PROCESSED|LINE|ECHO
        k32.SetConsoleMode(handle, sane)
    except Exception:
        pass


def set_console_processed(enable: bool) -> bool:
    """执行窗口内切换 ENABLE_PROCESSED_INPUT（幂等、失败静默）。

    2026-08-17（管道崩溃 P0 修复——真实入口复验教训第二实例）：
    此前定义在 main() 的 isatty 分支内——管道/非 tty 输入时 def 不执行
    → REPL 执行窗口调用 UnboundLocalError——任何管道驱动第一轮必崩
    （单元/集成测试不跑 main 全流程所以漏网）。提升模块级无条件定义
    （win32 门控；无控制台时 GetConsoleMode 失败返回 False——管道输入
    安全；与 reset_console_mode 同模式——可 import 单测锁定）。

    2026-09-15：返回 bool（是否切换成功）——调用方据此首次提示
    "Ctrl+C 回退为按键语义"（此前静默失败会让 Ctrl+C 行为不一致）。
    """
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        _K32 = ctypes.windll.kernel32
        _STD_INPUT = -10
        mode = ctypes.c_ulong()
        if not _K32.GetConsoleMode(_K32.GetStdHandle(_STD_INPUT),
                                   ctypes.byref(mode)):
            return False
        new_mode = (mode.value | 0x0001 if enable
                    else mode.value & ~0x0001)
        return bool(_K32.SetConsoleMode(_K32.GetStdHandle(_STD_INPUT),
                                        new_mode))
    except Exception:
        return False
