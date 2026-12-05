# ClearMark 净印 - Windows 一键启动脚本（供同一 Wi-Fi 下的 iPhone 快捷指令直连）
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

if (-not (Test-Path ".venv")) {
    Write-Host "[1/3] 正在创建 Python 虚拟环境 (.venv)..." -ForegroundColor Cyan
    python -m venv .venv
}

$venvPython = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
Write-Host "[2/3] 正在检查并安装依赖..." -ForegroundColor Cyan
& $venvPython -m pip install --upgrade pip -q
& $venvPython -m pip install -r requirements.txt -q

$localIPs = Get-NetIPAddress -AddressFamily IPv4 |
    Where-Object { $_.IPAddress -notlike "127.*" -and $_.IPAddress -notlike "169.254.*" -and $_.PrefixOrigin -ne "WellKnown" } |
    Select-Object -ExpandProperty IPAddress -Unique

Write-Host ""
Write-Host "======================================================" -ForegroundColor Green
Write-Host "  净印 ClearMark 免签去水印服务已启动！" -ForegroundColor Green
Write-Host "  本机访问：http://127.0.0.1:8000" -ForegroundColor Yellow
foreach ($ip in $localIPs) {
    Write-Host "  iPhone 同一 Wi-Fi 访问/快捷指令填写：http://${ip}:8000" -ForegroundColor Cyan
}
Write-Host "======================================================" -ForegroundColor Green
Write-Host ""

& $venvPython -m uvicorn app.main:app --host 0.0.0.0 --port 8000
