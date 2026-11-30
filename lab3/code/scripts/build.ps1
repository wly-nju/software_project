$ErrorActionPreference = 'Stop'
$taskRoot = Split-Path -Parent $PSScriptRoot
Push-Location -LiteralPath $taskRoot
try {
    $taskPython = Join-Path $taskRoot '.venv/Scripts/python.exe'
    if (-not (Test-Path -LiteralPath $taskPython)) { throw '请先创建.venv并安装依赖。' }
    & $taskPython -m build
    if ($LASTEXITCODE -ne 0) { throw '构建失败。' }
} finally { Pop-Location }
