"""
Shell 操作手册工具（按需阅读，零常驻上下文）。

设计原则：
- 手册不进入系统消息或工具描述（按需提取——模型不确定命令用法时调用本工具）
- 三端互通命令优先（Windows/macOS/Linux 均可用，如 rg/git/python），
  缺失时按当前环境推荐某一端命令（每端独立手册段，覆盖极端场景）
- 当前 Shell 由系统消息的 env_block 告知模型（Shell: pwsh/cmd/bash），
  模型按需取用对应段

注册：register_shell_manual(registry) —— 与 register_shell_tool 同构
"""

from __future__ import annotations

from typing import Any

# 手册文本（单源；三端互通优先 + 各端细节）
SHELL_MANUAL = """# Shell 操作手册（按需阅读）

## 任务 → 推荐命令（决策表，先查这里）
| 任务         | 推荐命令（PowerShell）                    | 勿用（问题）                    |
|--------------|------------------------------------------|--------------------------------|
| 目录树/递归  | Get-ChildItem -Recurse -Depth N          | tree（外部程序，GBK 乱码）      |
| 内容搜索     | rg / Select-String                       | grep / findstr（跨平台不一致） |
| 文件读写     | 专用工具 file_read / file_write / file_edit | cat / Get-Content 管道        |
| JSON 处理    | jq / ConvertFrom-Json                    | —                              |
| 列目录       | Get-ChildItem                            | dir /b（cmd 专有参数不兼容）   |

## 通用原则
- 优先使用三端互通命令（Windows/macOS/Linux 均可用）：rg（搜索）、git（版本控制）、python、node
- 文件读写/搜索优先用专用工具：file_read / file_write / file_edit / repo_map
- 不确定路径/命令是否存在时，先验证再执行（见各端"目录验证"）

## 三端互通命令表（优先）
| 操作     | 三端互通（推荐） | Windows PowerShell | cmd.exe     | Unix/macOS  |
|----------|-----------------|-------------------|-------------|-------------|
| 内容搜索 | rg              | Select-String     | findstr     | grep        |
| 列目录   | ls              | Get-ChildItem     | dir         | ls          |
| 查找文件 | fd              | Get-ChildItem -Recurse | dir /s   | find        |
| JSON 处理| jq              | ConvertFrom-Json  | —           | jq          |
| 查看文件 | cat             | Get-Content       | type        | cat         |

## PowerShell（7+）——当前常用 Shell
- 语法：双引号插值（"Hello $name"）、单引号原样（'text'）；反引号转义特殊字符
- **换行转义：用反引号 n（"line1`nline2"）；`\n` 是字面量不是换行**（Unix 习惯在 PowerShell 不适用）
- 链式：依赖命令用 `&&` 串联；不关心失败用 `;`；条件链 `cmd1; if ($?) { cmd2 }`
- 目录验证：Test-Path -LiteralPath <父目录>；创建目录：New-Item -ItemType Directory -Path
- 路径含空格：Remove-Item -LiteralPath "path with spaces\\file.txt"
- 调用含空格的可执行文件：& "path with spaces\\exe" args
- 优先完整 cmdlet 名（Get-ChildItem/Set-Content/Remove-Item），少用别名
- 子表达式 $(...)、数组 @(...)
- cmd 命令兼容边界：dir/cd/type/copy/del 等有别名（dir 无参可用），
  但 cmd 专有参数（如 dir /b、type 管道）不兼容——一律用对应 cmdlet 语法
  （列目录 Get-ChildItem、读文件 Get-Content）

## cmd.exe（Windows 5.1）
- 路径空格用双引号；环境变量 %VAR%；存在性检查 `if exist`
- 链式：`&&` 串联；目录验证：`if exist "path" (echo ok)`

## Unix/macOS（bash/zsh）
- 链式：`&&` 串联；`;` 不关心失败；`$(...)` 子命令
- 路径空格：引号包裹；目录验证：`ls <父目录>`

## 超时与输出
- 默认超时 {shell_timeout} 秒（可传 timeout 参数覆盖）；输出超过上限会被截断
- 命令输出很大时：先用 rg/Select-String 过滤，不要全量输出
"""


def register_shell_manual(registry: Any) -> None:
    """注册 shell_manual 工具（按需阅读手册，无参数）。

    Args:
        registry: 工具注册表（ToolRegistry）
    """
    registry.register(
        name="shell_manual",
        description=(
            "Shell 操作手册（按需阅读）：三端互通命令优先（rg/fd/jq），"
            "PowerShell/cmd/Unix 语法要点与命令对照表。"
            "不确定命令用法或想确认推荐命令时调用。"
        ),
        read_only=True,
        risk_level="low",
    )(shell_manual)


def shell_manual() -> str:
    """返回完整 Shell 操作手册（三端互通优先 + 各端细节）。

    超时值**不写死在手册里**（2026-10-19——此前写"30 秒"而实现是 120/600，
    反复漂移）⇒ 从 `ToolLimits.shell_default_timeout_s` 单源渲染。
    """
    from deeparche.builtin.limits import ToolLimits

    timeout = int(ToolLimits().shell_default_timeout_s)
    return SHELL_MANUAL.replace("{shell_timeout}", str(timeout))
