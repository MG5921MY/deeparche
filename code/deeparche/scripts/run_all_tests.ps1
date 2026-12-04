# DeepArche 全量回归（2026-08-17——并行驱动薄壳）
#
# 实际执行在 scripts/run_all_tests.py（统一入口）：
# - 并行执行（ThreadPoolExecutor——消除旧串行 PowerShell 管道开销）
# - WSL 自动本地副本（9P 挂载 IO 慢 100-300 倍——根因见 py 头注释）
# 本文件仅兼容旧调用方式（`pwsh scripts\run_all_tests.ps1 [-Python PY]`）。
#
# 用法：
#   pwsh scripts\run_all_tests.ps1                  # 默认解释器
#   pwsh scripts\run_all_tests.ps1 -Python "python" # 指定解释器

param(
    [string]$Python = "python"
)

$ErrorActionPreference = "Stop"

# 定位 code/deeparche（本脚本位于 <root>/code/deeparche/scripts/）
$codeDir = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $codeDir

& $Python "scripts\run_all_tests.py" --python $Python
exit $LASTEXITCODE
