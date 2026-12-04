"""
Shell 环境探测与执行参数（单源）——供环境快照与工具执行共用。

设计原则（对齐 Kilo packages/core/src/shell.ts + kilocode/powershell.ts）：
- Windows 默认 shell = pwsh 优先（which pwsh → powershell → git bash → cmd 兜底）：
  统一到 PowerShell——用户终端 / agent 执行 / 工具描述三端一致，
  避免"终端是 PowerShell、agent 执行是 cmd"的语法割裂
- 执行用显式 shell 参数（无 shell=True）——消除字符串注入歧义（生产级安全）
- PowerShell 调用注入 UTF-8 编码设置——根治 cmd/GBK 乱码
"""

from __future__ import annotations

import os
import platform
import shutil
import subprocess

#: Windows「不弹控制台窗口」的 `creationflags`（**单源**——2026-10-19）。
#: `CREATE_NO_WINDOW` 仅 Windows 存在 ⇒ 非 Windows 取 0（等价隐含默认）。
#: 用途：任何**批量子进程**（测试套件 / 检查脚本 / 构建脚本）都必须带上——
#: 否则 Windows 会为每个控制台子进程分配新窗口：139 个检查 × N 路并行
#: = 上百个闪烁窗口（W3-7 实测：用户被迫终止所有 py 进程）。
#: ⚠ **交互式**用途（如 `scripts/cli_interactive_check.py` 手工驱动真实 CLI）
#: **不得**用于——它需要可见控制台；机械守卫按此白名单豁免。
NO_WINDOW_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# PowerShell UTF-8 编码注入（Kilo powershell.ts setup 同款）：
# 输入/输出/管道编码统一 UTF-8——中文输出不再乱码
_PWSH_UTF8_SETUP = (
    "[Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false); "
    "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
    "$OutputEncoding = [Console]::OutputEncoding;"
)


def detect_shell_name() -> str:
    """探测执行 shell 名（cmd / powershell / pwsh / bash / zsh / sh...）。

    规则（Windows，对齐 Kilo win() 优先级）：
    - pwsh 存在 → pwsh（首选，统一 PowerShell 7+）
    - powershell 存在 → powershell（Windows PowerShell 5.1）
    - Git Bash 存在 → bash（三端互通命令友好）
    - 否则 → cmd（兜底）

    其他平台：SHELL 环境变量（默认 /bin/sh）

    Returns:
        shell 名（小写）
    """
    if platform.system() == "Windows":
        if shutil.which("pwsh"):
            return "pwsh"
        if shutil.which("powershell"):
            return "powershell"
        # Git Bash（与 Kilo gitbash() 同构：git 安装目录下 bash.exe）
        git = shutil.which("git")
        if git:
            bash = os.path.join(os.path.dirname(os.path.dirname(git)), "bin", "bash.exe")
            if os.path.isfile(bash):
                return "bash"
        return "cmd"
    shell = os.environ.get("SHELL", "/bin/sh")
    return shell.rsplit("/", 1)[-1] or "sh"


def shell_display_name(shell: str | None = None) -> str:
    """shell 名 → 展示名（工具描述用）。

    Args:
        shell: shell 名（None = 探测当前）

    Returns:
        展示名，如 "PowerShell 7+" / "cmd.exe" / "bash"
    """
    name = (shell or detect_shell_name()).lower()
    if name == "cmd":
        return "cmd.exe"
    if name == "pwsh":
        return "PowerShell 7+"
    if name == "powershell":
        return "Windows PowerShell 5.1"
    return name


def shell_command_args(command: str, shell: str | None = None) -> list[str]:
    """按 shell 构建显式执行参数（无 shell=True——消除注入歧义）。

    对齐 Kilo：
    - pwsh/powershell：-NoLogo -NoProfile -NonInteractive -Command <UTF-8 注入 + 命令>
    - cmd：cmd /c <命令>
    - bash/zsh/sh：<shell> -c <命令>

    Args:
        command: 待执行命令
        shell: shell 名（None = 探测当前）

    Returns:
        可直接交给 subprocess.run 的参数列表（shell=False）
    """
    name = (shell or detect_shell_name()).lower()
    if name in ("pwsh", "powershell"):
        # UTF-8 编码注入前置（分号语句，不改变命令语义；对齐 Kilo script()）
        return [name, "-NoLogo", "-NoProfile", "-NonInteractive",
                "-Command", f"{_PWSH_UTF8_SETUP}\n{command}"]
    if name == "cmd":
        return ["cmd", "/c", command]
    return [name, "-c", command]
