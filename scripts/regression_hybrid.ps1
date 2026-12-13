# 混合检索回归：同一份语料，只切 hybrid 开关（--no-hybrid vs 默认）。
#
#   --set all    = 181 条（100 主集 + 45 robust + 6 safety + 30 oral），与 BASELINE 分母一致
#   --set tables = 8 条窄表题；--set wide = 7 条宽表题
#
# 输出：data/reports/{时间戳}-{set}.json；报告里的 config.hybrid 字段标明是哪一臂。
# 结果解读见 docs/HYBRID.md §3。
$ErrorActionPreference = "Stop"
Set-Location (Split-Path $PSScriptRoot -Parent)
$env:PYTHONIOENCODING = "utf-8"
$env:VECTOR_BACKEND = "memory"      # 不依赖 Docker / Qdrant

$py = ".venv\Scripts\python.exe"
foreach ($set in @("all", "tables", "wide")) {
    foreach ($hybrid in @($false, $true)) {
        Write-Output "==================== set=$set hybrid=$hybrid ===================="
        if ($hybrid) {
            & $py scripts\eval.py --set $set
        } else {
            & $py scripts\eval.py --set $set --no-hybrid
        }
    }
}
Write-Output "ALL DONE"
