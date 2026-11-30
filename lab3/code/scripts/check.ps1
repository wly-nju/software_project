$ErrorActionPreference = 'Stop'
$taskRoot = Split-Path -Parent $PSScriptRoot
Push-Location -LiteralPath $taskRoot
try {
    $taskPython = Join-Path $taskRoot '.venv/Scripts/python.exe'
    if (-not (Test-Path -LiteralPath $taskPython)) { throw '请先创建.venv并安装依赖。' }
    & $taskPython -m pytest
    if ($LASTEXITCODE -ne 0) { throw '测试未通过。' }
    & $taskPython -m pylint src/ticketing tests
    if ($LASTEXITCODE -ne 0) { throw '代码风格检查未通过。' }
    & $taskPython -m compileall -q src
    if ($LASTEXITCODE -ne 0) { throw 'Python字节码编译未通过。' }
} finally { Pop-Location }
