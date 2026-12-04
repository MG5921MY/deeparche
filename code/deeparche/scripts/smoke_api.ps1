# DeepArche 真实 API 冒烟入口（2026-08-14 生产就绪）
#
# 转发到 scripts/smoke_api.py（设置 UTF-8——Windows GBK 控制台兼容）。
# 有 key 才跑真实（由 toml [providers.*].api_key = "${VAR}" 指定）；无 key 自动
# 跳过（跳过不影响退出码）。退出码非零 = 有尝试过的协议失败。
#
# 用法（项目根或 code/deeparche 目录均可）：
#   pwsh scripts\smoke_api.ps1
#   pwsh scripts\smoke_api.ps1 -Protocol compatible
#   pwsh scripts\smoke_api.ps1 -Provider mimo
param(
    [string]$Protocol = "",
    [string]$Provider = "",
    [string]$Timeout = ""
)

$ErrorActionPreference = "Stop"
$env:PYTHONIOENCODING = "utf-8"

# 定位 code/deeparche（本脚本位于 <root>/code/deeparche/scripts/）
$codeDir = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $codeDir

$args = @("scripts\smoke_api.py")
if ($Protocol) { $args += "--protocol"; $args += $Protocol }
if ($Provider) { $args += "--provider"; $args += $Provider }
if ($Timeout) { $args += "--timeout"; $args += $Timeout }

& python @args
exit $LASTEXITCODE
